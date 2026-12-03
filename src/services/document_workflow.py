"""Document lifecycle up to registered signing; no banking or payments."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import shutil
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from src.integrations.google_drive_errors import drive_error_hint
from src.integrations.company_card import CompanyDetails
from src.integrations.contract_terms import ContractInputError, ContractTerms
from src.integrations.document_workflow import (
    checked_path, compare_document, extract_document_text, file_hash, payload_digest, signed_day, snapshot,
    document_references, comparison_reference, normalize_document_text,
)
from src.models import (
    Brand, Contract, ContractStatus, Direction, DocumentArchiveJob, DocumentRequest, DocumentRequestRevision, FileAccessPermission,
    Project, SignedSubmission, User, UserRole,
)
from src.services.access import active_user_for_update, visible_projects
from src.services.audit import add_audit
from src.services.contracts import DraftFile
from src.services.workspace import Screen, amount, day
from src.integrations.registry_presentation import DOCUMENT_STATES
from src.integrations.financial_plan import build_financial_plan

logger = logging.getLogger(__name__)
STATUS = {"pending": "Ожидает решения", "returned": "Возвращена на исправление", "approved": "Утверждена",
          "accepted": "Подписание подтверждено", "rejected": "Возвращён на исправление"}


def creation_arguments(data):
    return dict(request_id=str(UUID(data["request_id"])), customer=CompanyDetails.model_validate(data["customer"]),
                executor=CompanyDetails.model_validate(data["executor"]), brand_id=data.get("brand_id"), new_brand=data.get("new_brand"),
                direction=Direction(data["direction"]), terms=ContractTerms.from_dict(data["terms"]),
                template_signature=data["template_signature"], template_kind=data.get("template_kind"),
                template_details=data.get("template_details"), explicit_payment_schedule=data.get("explicit_payment_schedule"),
                assigned_sales_telegram_id=data.get("assigned_sales_telegram_id"))


class DocumentWorkflow:
    PAGE_SIZE = 8

    def __init__(self, sessions, contracts):
        self.sessions, self.contracts = sessions, contracts
        self.root = contracts.output_root

    @asynccontextmanager
    async def _tx(self, telegram_id, private, action, *, owner=False, entity="document_requests", target=None):
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                if (not private or actor is None or actor.role not in (UserRole.OWNER, UserRole.PM, UserRole.SALES)
                        or (owner and actor.role != UserRole.OWNER)):
                    raise ContractInputError("Действие недоступно. Проверьте права и откройте личный чат с ботом.")
                yield session, actor
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity, target_id=target,
                          action=action, reason="owner_private" if owner else "private_staff", result="success")
        except Exception as error:
            try:
                async with self.sessions.begin() as session:
                    actor = await active_user_for_update(session, telegram_id)
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity, target_id=target,
                              action=action, reason="validation_or_access" if isinstance(error, ContractInputError) else "operation_failed",
                              result="denied" if isinstance(error, ContractInputError) else "failed")
            except Exception as audit_error:
                logger.error("Document failure audit unavailable error=%s", type(audit_error).__name__)
            if isinstance(error, ContractInputError):
                raise
            logger.error("Document action=%s error=%s", action, type(error).__name__)
            raise ContractInputError("Не удалось выполнить действие с документом. Проверьте БД и миграции.") from None

    @staticmethod
    def _scope(actor):
        return Project.id.in_(visible_projects(actor).with_only_columns(Project.id))

    async def _contract(self, session, actor, contract_id, *, lock=True):
        query = select(Contract, Project).select_from(Contract).join(Project).where(Contract.id == contract_id, self._scope(actor))
        if lock:
            query = query.with_for_update(of=(Project, Contract))
        row = (await session.execute(query)).first()
        if row is None:
            raise ContractInputError("Договор не найден среди доступных вам данных.")
        return row

    def _request_scope(self, actor):
        if actor.role == UserRole.OWNER:
            return True
        own = DocumentRequest.created_by == actor.id
        if actor.role == UserRole.SALES:
            own &= or_(DocumentRequest.project_id.is_(None),
                       DocumentRequest.project_id.in_(visible_projects(actor).with_only_columns(Project.id)))
        return own

    async def _request(self, session, actor, request_id):
        row = await session.scalar(select(DocumentRequest).where(DocumentRequest.id == request_id,
            self._request_scope(actor)).with_for_update())
        if row is None:
            raise ContractInputError("Заявка не найдена среди доступных вам данных.")
        return row

    async def submit(self, telegram_id, data, *, private):
        async with self._tx(telegram_id, private, "submit_contract_request") as (session, actor):
            payload = snapshot(data)
            args = creation_arguments(payload)
            payload.update(customer=args["customer"].model_dump(), executor=args["executor"].model_dump(),
                           terms=args["terms"].serialize(), request_id=args["request_id"])
            template, signature = await asyncio.to_thread(self.contracts.template_info, payload.get("template_kind"))
            if signature != payload["template_signature"]:
                raise ContractInputError("Шаблон изменился. Начните анкету заново, чтобы проверить новые условия.")
            profile = await asyncio.to_thread(self.contracts.template_profile, payload.get("template_kind"))
            from src.integrations.contract_templates import GEO_NOTICE, SEO_NOTICE, validate_template_terms
            from src.integrations.crm_templates import CRM_NOTICE
            from src.integrations.direct_templates import DIRECT_NOTICE
            from src.integrations.site_templates import SITE_NOTICE
            validate_template_terms(profile, args["terms"])
            payload["review_notice"] = {"geo": GEO_NOTICE, "seo": SEO_NOTICE, "crm": CRM_NOTICE,
                "direct": DIRECT_NOTICE, "site": SITE_NOTICE}.get(profile, "Условия настроенного шаблона." if template else
                    "Учебный черновик: не для подписания, в рабочий реестр не выгружается.")
            payload["review_plan"] = build_financial_plan(args["terms"], profile, details=payload.get("template_details"),
                explicit_schedule=payload.get("explicit_payment_schedule")).summary() if template else ""
            # Same request-before-project ordering as approval. Reading proposer
            # permissions never locks another user's row while holding this one.
            row = await session.scalar(select(DocumentRequest).where(DocumentRequest.request_key == args["request_id"]).with_for_update())
            project = await session.scalar(select(Project).where(Project.inn == args["customer"].inn).with_for_update())
            if actor.role == UserRole.SALES and project and project.assigned_sales_id != actor.id:
                raise ContractInputError("Анкету нельзя отправить. Проверьте назначение проекта у собственника.")
            # New clients prepared by sales are assigned explicitly as part of
            # the owner's approval, never as a side effect of a staff upload.
            if actor.role == UserRole.SALES:
                payload["assigned_sales_telegram_id"] = actor.telegram_id
                payload["assigned_sales_name"] = actor.full_name
            if row:
                if row.created_by != actor.id or row.kind != "create":
                    raise ContractInputError("Анкету нельзя отправить. Начните новую анкету.")
                if row.status == "approved":
                    return row.id
                if row.status == "pending":
                    if payload_digest(row.payload) != payload_digest(payload):
                        raise ContractInputError("Заявка уже на согласовании. Сначала отзовите её в «Моих заявках».")
                    return row.id
                row.payload, row.status, row.revision = payload, "pending", row.revision + 1
                row.project_id = project.id if project else None
                row.reviewed_by, row.reviewed_at, row.review_comment = None, None, None
            else:
                row = DocumentRequest(request_key=args["request_id"], kind="create", created_by=actor.id,
                    project_id=project.id if project else None, payload=payload, status="pending", revision=1)
                session.add(row)
                await session.flush()
            session.add(DocumentRequestRevision(request_id=row.id, revision=row.revision, payload=deepcopy(payload), status="pending"))
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="document_requests", target_id=row.id,
                      action="request_submitted", reason=f"revision={row.revision}", result="success")
            return row.id

    async def requests(self, telegram_id, *, private, page=0, inbox=False):
        if not 0 <= page <= 10000:
            raise ContractInputError("Некорректная страница.")
        async with self._tx(telegram_id, private, "list_document_requests", owner=inbox) as (session, actor):
            stmt = select(DocumentRequest).where(self._request_scope(actor))
            if inbox:
                stmt = stmt.where(DocumentRequest.status == "pending")
            else:
                stmt = stmt.where(DocumentRequest.created_by == actor.id)
            rows = list((await session.scalars(stmt.order_by(DocumentRequest.id.desc()).offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all())
            lines, buttons = ["На согласовании" if inbox else "Мои заявки"], []
            for row in rows[:self.PAGE_SIZE]:
                label = "Анкета договора" if row.kind == "create" else "Выдача подписанного файла"
                lines.append(f"№ {row.id} · {label} · {STATUS[row.status]}")
                buttons.append((f"№ {row.id} · {label}", f"request:{row.id}"))
            if not rows:
                lines.append("Заявок пока нет.")
            prefix = "inbox" if inbox else "mine"
            if page:
                buttons.append(("← Назад", f"{prefix}:{page - 1}"))
            if len(rows) > self.PAGE_SIZE:
                buttons.append(("Далее →", f"{prefix}:{page + 1}"))
            if actor.role == UserRole.OWNER:
                buttons.append(("Подписанные на проверку", "signatures:0"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def request_view(self, telegram_id, request_id, *, private):
        async with self._tx(telegram_id, private, "view_document_request", target=request_id) as (session, actor):
            row = await self._request(session, actor, request_id)
            lines = [f"Заявка № {row.id} · редакция {row.revision}\n{STATUS[row.status]}"]
            if row.kind == "create":
                data = row.payload
                terms = ContractTerms.from_dict(data["terms"])
                lines += [f"Заказчик: {data['customer']['legal_entity_name']} · ИНН {data['customer']['inn']}",
                          f"Исполнитель: {data['executor']['legal_entity_name']} · ИНН {data['executor']['inn']}",
                          f"Бренд: {data.get('brand_name') or data.get('new_brand') or data.get('brand_id')}\nНаправление: {data['direction']}",
                          f"Договор № {terms.number} от {day(terms.agreement_date)}\nСрок: {day(terms.start_date)} — {day(terms.end_date)}\n"
                          f"Услуги: {terms.services}\nСтоимость: {amount(terms.amount)}\n"
                          f"Периодичность: {'ежемесячно' if terms.billing_type == 'monthly' else 'разово'}\nОплата: {terms.payment_terms}",
                          "Реквизиты заказчика:\n" + self._details(data["customer"]),
                          "Реквизиты исполнителя:\n" + self._details(data["executor"])]
                if data.get("template_details"):
                    lines.append("Данные шаблона и приложений:\n" + self._details(data["template_details"]))
                if data.get("explicit_payment_schedule"):
                    lines.append("График:\n" + self._details(data["explicit_payment_schedule"]))
                lines.append(f"Менеджер: {data.get('assigned_sales_name') or 'Не выбран; назначение не меняется'}")
                if data.get("review_notice"):
                    lines.append(data["review_notice"])
                if data.get("review_plan"):
                    lines.append(data["review_plan"])
            else:
                contract, project = await self._contract(session, actor, row.contract_id)
                lines.append(f"{project.legal_entity_name}\nДоговор № {contract.contract_number}\n"
                             "Разрешение на одну выдачу зарегистрированного подписанного файла, срок — 1 час.")
            if row.review_comment:
                lines.append("Комментарий: " + row.review_comment)
            buttons = []
            if actor.role == UserRole.OWNER and row.status == "pending":
                action = "approve" if row.kind == "create" else "grant"
                buttons += [("Утвердить и создать договор" if row.kind == "create" else "Разрешить одну выдачу",
                             f"{action}:{row.id}:{row.revision}"),
                            ("Вернуть с комментарием", f"return:{row.id}:{row.revision}")]
            if row.created_by == actor.id and row.status == "pending":
                buttons.append(("Отозвать заявку", f"withdraw:{row.id}:{row.revision}"))
            if row.kind == "create" and row.created_by == actor.id and row.status == "returned":
                buttons.append(("Исправить анкету", f"restore:{row.id}:{row.revision}"))
            if row.contract_id:
                buttons.append(("Открыть договор", f"contract:{row.contract_id}"))
                if row.kind == "access" and row.status == "approved":
                    buttons.append(("Получить подписанный файл", f"signed_file:{row.contract_id}"))
            buttons.append(("Мои заявки", "mine:0"))
            buttons.append(("История согласования", f"request_history:{row.id}:0"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def request_history(self, telegram_id, request_id, *, private, page=0):
        if not 0 <= page <= 10000:
            raise ContractInputError("Некорректная страница.")
        async with self._tx(telegram_id, private, "request_revision_history", target=request_id) as (session, actor):
            request = await self._request(session, actor, request_id)
            records = (await session.execute(select(DocumentRequestRevision, User.full_name).select_from(DocumentRequestRevision)
                .outerjoin(User, DocumentRequestRevision.reviewed_by == User.id).where(DocumentRequestRevision.request_id == request.id)
                .order_by(DocumentRequestRevision.revision.desc()).offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all()
            lines = [f"История заявки № {request.id}"]
            for revision, reviewer in records[:self.PAGE_SIZE]:
                text = f"Редакция {revision.revision} · {STATUS[revision.status]}"
                if request.kind == "create":
                    terms = ContractTerms.from_dict(revision.payload["terms"])
                    text += f"\n№ {terms.number} · {amount(terms.amount)}\n{terms.services}\nСрок: {day(terms.start_date)} — {day(terms.end_date)}"
                if reviewer:
                    text += "\nРассмотрел: " + reviewer
                if revision.review_comment:
                    text += "\nПричина возврата: " + revision.review_comment
                lines.append(text)
            buttons = []
            if page:
                buttons.append(("← Назад", f"request_history:{request.id}:{page - 1}"))
            if len(records) > self.PAGE_SIZE:
                buttons.append(("Далее →", f"request_history:{request.id}:{page + 1}"))
            buttons.append(("К заявке", f"request:{request.id}"))
            return Screen("\n\n".join(lines), tuple(buttons))

    @staticmethod
    def _details(value):
        from src.integrations.contract_templates import GEO_LABELS, SEO_LABELS
        from src.integrations.crm_templates import CRM_LABELS
        from src.integrations.direct_templates import DIRECT_LABELS
        from src.integrations.site_templates import SITE_LABELS
        labels = {"legal_entity_name": "Юрлицо", "inn": "ИНН", "kpp": "КПП", "ogrn": "ОГРН",
                  "address": "Адрес", "signer_name": "Подписант", "signer_position": "Должность подписанта",
                  "signer_basis": "Основание полномочий", "phone": "Телефон", "email": "Email",
                  "bank_details": "Банковские реквизиты", "bank_name": "Банк", "account": "Расчётный счёт",
                  "correspondent_account": "Корреспондентский счёт", "bik": "БИК", "name": "Платёж",
                  "amount": "Сумма", "due_date": "Дата платежа", "period_start": "Начало периода", "period_end": "Конец периода"}
        for mapping in (GEO_LABELS, SEO_LABELS, CRM_LABELS, DIRECT_LABELS, SITE_LABELS):
            labels.update({field: title for title, field in mapping.items()})
        def render(item):
            if isinstance(item, dict):
                return "\n".join(f"{labels.get(key, 'Дополнительные данные')}: {render(text)}" for key, text in item.items())
            if isinstance(item, list):
                return "\n".join(f"{index}. {render(text)}" for index, text in enumerate(item, 1))
            return str(item) if item is not None else "не указано"
        return render(value)

    async def approve(self, telegram_id, request_id, revision, *, private):
        async with self._tx(telegram_id, private, "review_creation_request", owner=True, target=request_id) as (session, actor):
            row = await self._request(session, actor, request_id)
            if row.kind != "create" or row.revision != revision or row.status not in {"pending", "approved"}:
                raise ContractInputError("Заявка изменилась. Откройте её заново.")
            data = deepcopy(row.payload)
        # ContractService locks and verifies the exact snapshot again, and commits
        # the generated contract, approval, audit and archive jobs atomically.
        return await self.contracts.create(telegram_id, **creation_arguments(data),
                                           approval_request_id=request_id, approval_revision=revision)

    async def return_request(self, telegram_id, request_id, revision, comment, *, private, withdraw=False):
        comment = comment.strip()
        if not comment or len(comment) > 1000:
            raise ContractInputError("Комментарий: от 1 до 1000 символов.")
        async with self._tx(telegram_id, private, "return_document_request", owner=not withdraw, target=request_id) as (session, actor):
            row = await self._request(session, actor, request_id)
            if row.status != "pending" or row.revision != revision or (withdraw and row.created_by != actor.id):
                raise ContractInputError("Заявка изменилась или уже рассмотрена.")
            row.status, row.review_comment = "returned", comment
            row.reviewed_by, row.reviewed_at = actor.id, datetime.now(timezone.utc)
            history = await session.get(DocumentRequestRevision, (row.id, row.revision))
            if history is None:
                raise ContractInputError("История редакции недоступна.")
            history.status, history.review_comment = "returned", comment
            history.reviewed_by, history.reviewed_at = actor.id, row.reviewed_at

    async def comment_context(self, telegram_id, object_id, revision, *, private, signature=False):
        async with self._tx(telegram_id, private, "start_document_return", owner=True,
                            entity="signed_submissions" if signature else "document_requests", target=object_id) as (session, actor):
            row = await session.get(SignedSubmission, object_id) if signature else await self._request(session, actor, object_id)
            if row is None or row.status != "pending" or (not signature and row.revision != revision):
                raise ContractInputError("Документ уже рассмотрен или изменился.")

    async def restore(self, telegram_id, request_id, revision, *, private):
        async with self._tx(telegram_id, private, "restore_returned_request", target=request_id) as (session, actor):
            row = await self._request(session, actor, request_id)
            if row.created_by != actor.id or row.kind != "create" or row.status != "returned" or row.revision != revision:
                raise ContractInputError("Эту анкету нельзя восстановить для исправления.")
            return {**deepcopy(row.payload), "owner_id": telegram_id, "nonce": uuid4().hex[:16], "prompt_id": None}

    async def upload_context(self, telegram_id, contract_id, *, private):
        async with self._tx(telegram_id, private, "start_signed_upload", entity="contracts", target=contract_id) as (session, actor):
            contract, _ = await self._contract(session, actor, contract_id)
            if contract.status != ContractStatus.DRAFT or (contract.terms_json or {}).get("demo"):
                raise ContractInputError("Загрузка доступна для рабочего черновика по утверждённому шаблону.")
            return contract.contract_number

    async def _compare_submission(self, contract, path):
        references = document_references(self.root, docx_path=contract.file_docx_path, pdf_path=contract.file_pdf_path)
        canonical_kind = "docx" if "docx" in references else "pdf"
        selected_kind, reference = comparison_reference(references, path.suffix)
        hashes = {kind: await asyncio.to_thread(file_hash, original) for kind, original in references.items()}
        uploaded_hash = await asyncio.to_thread(file_hash, path)
        text = await asyncio.to_thread(extract_document_text, path)
        reference_text = text if uploaded_hash == hashes[selected_kind] else await asyncio.to_thread(extract_document_text, reference)
        terms = contract.terms_json or {}
        checks = await asyncio.to_thread(compare_document, text, reference_text, number=contract.contract_number,
            customer_inn=(terms.get("customer_snapshot") or {}).get("inn"),
            executor_inn=(terms.get("executor_snapshot") or {}).get("inn"), amount=contract.total_amount,
            customer_snapshot=terms.get("customer_snapshot"), executor_snapshot=terms.get("executor_snapshot"))
        exact = uploaded_hash == hashes[selected_kind]
        same_text = bool(text.strip()) and normalize_document_text(text) == normalize_document_text(reference_text)
        checks.update(comparison_version=2, comparison_reference_format=selected_kind,
                      canonical_reference_format=canonical_kind, reference_hashes=hashes,
                      file_match="identical" if exact else "extracted_text" if same_text else "differences")
        if selected_kind != path.suffix.lower().lstrip("."):
            checks["warnings"].append("Эталон того же формата недоступен. Сравнение разных форматов требует ручной сверки разметки.")
        return checks, hashes[canonical_kind], uploaded_hash

    async def _verify_submission_sources(self, contract, submission):
        checks = submission.checks or {}
        canonical = checks.get("canonical_reference_format") or ("docx" if contract.file_docx_path else "pdf")
        fields = {"docx": contract.file_docx_path, "pdf": contract.file_pdf_path}
        if canonical not in fields or not fields[canonical]:
            raise ContractInputError("Эталон документа недоступен.")
        reference = checked_path(self.root, fields[canonical])
        if await asyncio.to_thread(file_hash, reference) != submission.reference_sha256:
            raise ContractInputError("Файлы изменились после сверки. Загрузите экземпляр заново.")
        for kind, expected in checks.get("reference_hashes", {}).items():
            if kind not in fields or not fields[kind]:
                raise ContractInputError("Эталон документа изменился после сверки.")
            path = checked_path(self.root, fields[kind])
            if await asyncio.to_thread(file_hash, path) != expected:
                raise ContractInputError("Файлы изменились после сверки. Загрузите экземпляр заново.")

    async def upload(self, telegram_id, contract_id, upload_key, content, suffix, signing_date, *, private):
        directory = self.root / "signed" / uuid4().hex
        committed = False
        try:
            async with self._tx(telegram_id, private, "submit_signed_document", entity="contracts", target=contract_id) as (session, actor):
                contract, _ = await self._contract(session, actor, contract_id)
                if suffix not in {".pdf", ".docx"} or not 0 < len(content) <= 10 * 1024 * 1024:
                    raise ContractInputError("Нужен PDF или DOCX размером до 10 МБ.")
                existing = await session.scalar(select(SignedSubmission).where(SignedSubmission.upload_key == upload_key))
                if existing:
                    if existing.created_by != actor.id or existing.contract_id != contract.id:
                        raise ContractInputError("Загрузка недоступна.")
                    return existing.id
                if contract.status != ContractStatus.DRAFT or (contract.terms_json or {}).get("demo"):
                    raise ContractInputError("Договор уже подписан, заменён или не является рабочим черновиком.")
                signing_date = signed_day(signing_date, today=datetime.now(ZoneInfo("Europe/Moscow")).date())
                await asyncio.to_thread(directory.mkdir, mode=0o700, parents=True, exist_ok=False)
                path = directory / ("signed" + suffix)
                await asyncio.to_thread(path.write_bytes, content)
                checks, reference_hash, uploaded_hash = await self._compare_submission(contract, path)
                row = SignedSubmission(upload_key=str(UUID(upload_key)), contract_id=contract.id, created_by=actor.id,
                    status="pending", contract_version=contract.version, signed_date=signing_date, file_path=str(path),
                    file_sha256=uploaded_hash, reference_sha256=reference_hash, checks=checks)
                session.add(row)
                await session.flush()
                result = row.id
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="signed_submissions", target_id=row.id,
                          action="signed_document_submitted", reason="human_verification_required", result="success")
            committed = True
            return result
        finally:
            if not committed and directory.exists():
                await asyncio.to_thread(shutil.rmtree, directory, True)

    async def signatures(self, telegram_id, *, private, page=0):
        if not 0 <= page <= 10000:
            raise ContractInputError("Некорректная страница.")
        async with self._tx(telegram_id, private, "list_signed_reviews", owner=True, entity="signed_submissions") as (session, _):
            rows = (await session.execute(select(SignedSubmission, Contract.contract_number).select_from(SignedSubmission)
                .join(Contract, SignedSubmission.contract_id == Contract.id)
                .where(SignedSubmission.status == "pending").order_by(SignedSubmission.id)
                .offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all()
            buttons = [(f"№ {number} · экземпляр {row.id}", f"signature:{row.id}") for row, number in rows[:self.PAGE_SIZE]]
            if page:
                buttons.append(("← Назад", f"signatures:{page - 1}"))
            if len(rows) > self.PAGE_SIZE:
                buttons.append(("Далее →", f"signatures:{page + 1}"))
            buttons.append(("Анкеты и разрешения", "inbox:0"))
            return Screen("Подписанные экземпляры на проверку" if rows else "Подписанных экземпляров на проверку нет.", tuple(buttons))

    async def signature_view(self, telegram_id, submission_id, *, private):
        async with self._tx(telegram_id, private, "view_signed_review", entity="signed_submissions", target=submission_id) as (session, actor):
            row = await session.get(SignedSubmission, submission_id)
            if row is None:
                raise ContractInputError("Экземпляр не найден.")
            contract, project = await self._contract(session, actor, row.contract_id)
            if actor.role != UserRole.OWNER and row.created_by != actor.id:
                raise ContractInputError("Экземпляр не найден среди доступных вам данных.")
            checks = row.checks
            lines = [f"Экземпляр № {row.id} · {STATUS[row.status]}", f"Договор № {contract.contract_number}, версия {row.contract_version}\n"
                     f"{project.legal_entity_name}\nУказанная дата подписания: {day(row.signed_date)}",
                     "Сверка текста: " + (", ".join(checks.get("matched", [])) or "совпадения не подтверждены")]
            lines += checks.get("warnings", [])
            selected = checks.get("comparison_reference_format")
            if selected:
                lines.append(f"Эталон для сравнения: {selected.upper()} выданного черновика.")
            if checks.get("file_match") == "identical":
                lines.append("Файл полностью совпадает с выданным черновиком, без изменений. Решение о регистрации подписи остаётся за собственником.")
            elif checks.get("file_match") == "extracted_text":
                lines.append("Извлечённый текст совпадает с текстом выданного черновика.")
            lines.append("Наличие и подлинность подписей бот не подтверждает. Собственник должен открыть файл и проверить его вручную.")
            if row.status == "pending":
                lines.append("При регистрации этого экземпляра остальные ожидающие экземпляры того же договора будут закрыты.")
            if row.review_comment:
                lines.append("Комментарий: " + row.review_comment)
            buttons = []
            if row.status == "pending" and contract.status == ContractStatus.DRAFT:
                buttons.append(("Повторить сверку", f"recheck:{row.id}"))
            if actor.role == UserRole.OWNER:
                buttons.append(("Открыть загруженный экземпляр", f"preview:{row.id}"))
                if contract.status == ContractStatus.DRAFT:
                    buttons.append(("Открыть согласованный PDF", f"draft_source:{contract.id}:pdf"))
                if row.status == "pending":
                    buttons += [("Проверка выполнена — зарегистрировать подпись", f"accept:{row.id}"),
                                ("Вернуть с комментарием", f"reject:{row.id}")]
            buttons.append(("К договору", f"contract:{contract.id}"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def recheck(self, telegram_id, submission_id, *, private):
        async with self._tx(telegram_id, private, "recheck_signed_document", entity="signed_submissions", target=submission_id) as (session, actor):
            row = await session.get(SignedSubmission, submission_id)
            if row is None:
                raise ContractInputError("Экземпляр не найден.")
            contract, _ = await self._contract(session, actor, row.contract_id)
            row = await session.get(SignedSubmission, submission_id, with_for_update=True, populate_existing=True)
            if actor.role != UserRole.OWNER and row.created_by != actor.id:
                raise ContractInputError("Экземпляр не найден среди доступных вам данных.")
            if row.status != "pending" or contract.status != ContractStatus.DRAFT or row.contract_version != contract.version:
                raise ContractInputError("Повторная сверка доступна только для ожидающего проверки экземпляра рабочего черновика.")
            path = checked_path(self.root, row.file_path)
            if await asyncio.to_thread(file_hash, path) != row.file_sha256:
                raise ContractInputError("Загруженный файл изменился. Сверка остановлена.")
            await self._verify_submission_sources(contract, row)
            checks, reference_hash, _ = await self._compare_submission(contract, path)
            row.checks, row.reference_sha256 = checks, reference_hash

    async def accept(self, telegram_id, submission_id, *, private):
        async with self._tx(telegram_id, private, "accept_signed_document", owner=True,
                            entity="signed_submissions", target=submission_id) as (session, actor):
            row = await session.get(SignedSubmission, submission_id)
            if row is None:
                raise ContractInputError("Экземпляр не найден.")
            contract, _ = await self._contract(session, actor, row.contract_id)
            row = await session.get(SignedSubmission, submission_id, with_for_update=True, populate_existing=True)
            if row.status == "accepted" and contract.signed_submission_id == row.id:
                return contract.id
            if row.status != "pending" or contract.status != ContractStatus.DRAFT or contract.version != row.contract_version:
                raise ContractInputError("Договор или решение изменились. Откройте карточку заново.")
            path = checked_path(self.root, row.file_path)
            if await asyncio.to_thread(file_hash, path) != row.file_sha256:
                raise ContractInputError("Файлы изменились после сверки. Загрузите экземпляр заново.")
            await self._verify_submission_sources(contract, row)
            row.status, row.reviewed_by, row.reviewed_at = "accepted", actor.id, datetime.now(timezone.utc)
            contract.status, contract.signed_submission_id, contract.signed_date = ContractStatus.SIGNED, row.id, row.signed_date
            for other in (await session.scalars(select(SignedSubmission).where(
                SignedSubmission.contract_id == contract.id, SignedSubmission.id != row.id,
                SignedSubmission.status == "pending").order_by(SignedSubmission.id).with_for_update())).all():
                other.status, other.review_comment = "rejected", "Другой экземпляр этого договора уже зарегистрирован."
                other.reviewed_by, other.reviewed_at = actor.id, datetime.now(timezone.utc)
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="signed_submissions", target_id=other.id,
                          action="close_obsolete_signed_submission", reason=f"registered_submission={row.id}", result="success")
            session.add(DocumentArchiveJob(job_key=f"signed:{row.id}", contract_id=contract.id, kind="signed",
                file_path=row.file_path, file_sha256=row.file_sha256, status="pending", attempts=0))
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="contracts", target_id=contract.id,
                      action="register_signed_document", reason=f"submission_id={row.id};human_confirmed", result="success")
            return contract.id

    async def reject(self, telegram_id, submission_id, comment, *, private):
        if not comment.strip() or len(comment) > 1000:
            raise ContractInputError("Комментарий: от 1 до 1000 символов.")
        async with self._tx(telegram_id, private, "reject_signed_document", owner=True,
                            entity="signed_submissions", target=submission_id) as (session, actor):
            row = await session.get(SignedSubmission, submission_id, with_for_update=True)
            if row is None or row.status != "pending":
                raise ContractInputError("Экземпляр уже рассмотрен или недоступен.")
            row.status, row.review_comment = "rejected", comment.strip()
            row.reviewed_by, row.reviewed_at = actor.id, datetime.now(timezone.utc)
            return row.contract_id

    async def preview(self, telegram_id, submission_id, *, private):
        async with self._tx(telegram_id, private, "preview_signed_document", owner=True,
                            entity="signed_submissions", target=submission_id) as (session, _):
            row = await session.get(SignedSubmission, submission_id)
            if row is None:
                raise ContractInputError("Экземпляр не найден.")
            return await self._file(row), Path(row.file_path).suffix

    async def _file(self, row):
        path = checked_path(self.root, row.file_path)
        if await asyncio.to_thread(file_hash, path) != row.file_sha256:
            raise ContractInputError("Контрольная сумма файла изменилась. Выдача остановлена.")
        return await asyncio.to_thread(path.read_bytes)

    async def request_file(self, telegram_id, contract_id, *, private):
        async with self._tx(telegram_id, private, "request_signed_file", entity="contracts", target=contract_id) as (session, actor):
            contract, project = await self._contract(session, actor, contract_id, lock=False)
            if contract.status != ContractStatus.SIGNED or contract.signed_submission_id is None:
                raise ContractInputError("Зарегистрированного подписанного экземпляра пока нет.")
            key = f"access:{actor.id}:{contract.id}:{contract.signed_submission_id}"
            row = await session.scalar(select(DocumentRequest).where(DocumentRequest.request_key == key).with_for_update())
            if row and row.status == "pending":
                return row.id
            if row:
                row.status, row.revision, row.review_comment = "pending", row.revision + 1, None
                row.reviewed_by, row.reviewed_at = None, None
            else:
                row = DocumentRequest(request_key=key, kind="access", created_by=actor.id, project_id=project.id,
                    contract_id=contract.id, status="pending", revision=1, payload={"signed_submission_id": contract.signed_submission_id})
                session.add(row)
                await session.flush()
            session.add(DocumentRequestRevision(request_id=row.id, revision=row.revision, payload=deepcopy(row.payload), status="pending"))
            return row.id

    async def grant(self, telegram_id, request_id, revision, *, private):
        async with self._tx(telegram_id, private, "grant_signed_file", owner=True, target=request_id) as (session, actor):
            row = await self._request(session, actor, request_id)
            if row.kind != "access" or row.revision != revision or row.status not in {"pending", "approved"}:
                raise ContractInputError("Запрос изменился. Откройте его заново.")
            if row.status == "approved":
                return row.contract_id
            target = await session.get(User, row.created_by)
            if target is None or not target.is_active or target.role not in {UserRole.OWNER, UserRole.PM, UserRole.SALES}:
                raise ContractInputError("Сотрудник больше не имеет доступа.")
            contract, _ = await self._contract(session, target, row.contract_id)
            if contract.status != ContractStatus.SIGNED or contract.signed_submission_id != row.payload["signed_submission_id"]:
                raise ContractInputError("Подписанная версия изменилась. Требуется новый запрос.")
            permission = FileAccessPermission(user_id=target.id, contract_id=contract.id, signed_submission_id=contract.signed_submission_id,
                is_used=False, granted_by=actor.id, expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
            session.add(permission)
            await session.flush()
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="file_access_permissions", target_id=permission.id,
                      action="grant_signed_file", reason=f"request={row.id};submission={contract.signed_submission_id}", result="success")
            row.status, row.reviewed_by, row.reviewed_at = "approved", actor.id, datetime.now(timezone.utc)
            history = await session.get(DocumentRequestRevision, (row.id, row.revision))
            if history is None:
                raise ContractInputError("История редакции недоступна.")
            history.status, history.reviewed_by, history.reviewed_at = "approved", actor.id, row.reviewed_at
            return contract.id

    async def signed_file(self, telegram_id, contract_id, *, private):
        async with self._tx(telegram_id, private, "download_signed_file", entity="contracts", target=contract_id) as (session, actor):
            contract, _ = await self._contract(session, actor, contract_id)
            if contract.status != ContractStatus.SIGNED or contract.signed_submission_id is None:
                raise ContractInputError("Зарегистрированный подписанный файл недоступен.")
            grant = None
            if actor.role != UserRole.OWNER:
                grant = await session.scalar(select(FileAccessPermission).where(
                    FileAccessPermission.user_id == actor.id, FileAccessPermission.contract_id == contract.id,
                    FileAccessPermission.signed_submission_id == contract.signed_submission_id,
                    FileAccessPermission.is_used.is_(False), FileAccessPermission.expires_at > datetime.now(timezone.utc),
                ).order_by(FileAccessPermission.id).limit(1).with_for_update())
                if grant is None:
                    raise ContractInputError("Нужно новое разовое разрешение собственника. Нажмите «Запросить подписанный файл».")
            row = await session.get(SignedSubmission, contract.signed_submission_id)
            if row is None or row.status != "accepted" or row.contract_id != contract.id:
                raise ContractInputError("Подписанный экземпляр недоступен.")
            content = await self._file(row)
            if grant:
                grant.is_used = True
            return content, Path(row.file_path).suffix

    async def document_screen(self, telegram_id, contract_id, *, private):
        async with self._tx(telegram_id, private, "document_status", entity="contracts", target=contract_id) as (session, actor):
            contract, project = await self._contract(session, actor, contract_id)
            latest = await session.scalar(select(SignedSubmission).where(SignedSubmission.contract_id == contract.id)
                .order_by(SignedSubmission.id.desc()).limit(1))
            jobs = list((await session.scalars(select(DocumentArchiveJob).where(DocumentArchiveJob.contract_id == contract.id)
                .order_by(DocumentArchiveJob.id))).all())
            labels = {"pending": "В очереди", "running": "Выгружается", "retry": "Ожидает повтора", "synced": "Сохранён на Google Диске", "failed": "Ошибка выгрузки"}
            lines = [f"Оформление · договор № {contract.contract_number}\n{project.legal_entity_name}",
                     f"Документ: {DOCUMENT_STATES[contract.status.value]}"]
            buttons = []
            if latest:
                lines.append(f"Последний загруженный экземпляр: {STATUS[latest.status]}")
                if latest.review_comment:
                    lines.append("Комментарий: " + latest.review_comment)
                if actor.role == UserRole.OWNER or latest.created_by == actor.id:
                    buttons.append(("Проверка экземпляра", f"signature:{latest.id}"))
            if contract.status == ContractStatus.DRAFT:
                buttons.append(("Загрузить подписанный экземпляр", f"upload:{contract.id}"))
            if contract.status == ContractStatus.SIGNED:
                lines.append(f"Зарегистрированный экземпляр: № {contract.signed_submission_id}\nДата подписания: {day(contract.signed_date)}\n"
                             f"Оплата проекта: {project.payment_status.value}. Регистрация подписи не изменяет оплату.")
                if actor.role == UserRole.OWNER:
                    buttons.append(("Скачать подписанный файл", f"signed_file:{contract.id}"))
                else:
                    buttons += [("Запросить подписанный файл", f"file_request:{contract.id}"),
                                ("Скачать по разовому разрешению", f"signed_file:{contract.id}")]
            if jobs:
                kinds = {"draft_docx": "Черновик Word", "draft_pdf": "Черновик PDF", "signed": "Подписанный экземпляр", "invoice_docx": "Счёт Word", "invoice_pdf": "Счёт PDF", "closing_docx": "Акт/УПД Word", "closing_pdf": "Акт/УПД PDF"}
                lines.append("Хранение файлов:\n" + "\n".join(f"{kinds.get(job.kind, 'Документ')}: {labels[job.status]}" for job in jobs))
                if not getattr(self.contracts.settings, "google_drive_sync_enabled", True) or not getattr(self.contracts.settings, "google_drive_folder_id", ""):
                    lines.append("Выгрузка на Google Диск выключена или не настроена. Файлы сохранены локально.")
                if actor.role == UserRole.OWNER:
                    for job in jobs:
                        if job.error_code:
                            hint = drive_error_hint(job.error_code)
                            lines.append(f"Выгрузка #{job.id}: {job.error_code}" + ("\n" + hint if hint else ""))
                if actor.role == UserRole.OWNER and any(job.status == "failed" for job in jobs):
                    buttons.append(("Повторить выгрузку на Диск", f"retry_archive:{contract.id}"))
            buttons.append(("Обновить состояние", f"documents:{contract.id}"))
            buttons.append(("К договору", f"contract:{contract.id}"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def retry_archive(self, telegram_id, contract_id, *, private):
        async with self._tx(telegram_id, private, "retry_document_archive", owner=True, entity="contracts", target=contract_id) as (session, actor):
            await self._contract(session, actor, contract_id)
            for job in (await session.scalars(select(DocumentArchiveJob).where(
                DocumentArchiveJob.contract_id == contract_id, DocumentArchiveJob.status == "failed").with_for_update())).all():
                job.status, job.attempts, job.error_code, job.next_attempt_at = "pending", 0, None, None

    async def notification_targets(self, telegram_id, object_id, *, private, signature=False, owners=False):
        async with self._tx(telegram_id, private, "document_notification_targets", entity="signed_submissions" if signature else "document_requests", target=object_id) as (session, actor):
            if signature:
                row = await session.get(SignedSubmission, object_id)
                if row is None:
                    return []
                await self._contract(session, actor, row.contract_id)
                if actor.role != UserRole.OWNER and row.created_by != actor.id:
                    return []
            else:
                row = await self._request(session, actor, object_id)
            if owners:
                return list((await session.scalars(select(User.telegram_id).where(User.role == UserRole.OWNER, User.is_active))).all())
            if actor.role != UserRole.OWNER:
                return []
            target = await session.get(User, row.created_by)
            if target is None or not target.is_active or target.role == UserRole.DISABLED:
                return []
            return [target.telegram_id]

    async def record_notification(self, telegram_id, object_id, *, signature, success):
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                target_entity="signed_submissions" if signature else "document_requests", target_id=object_id,
                action="document_notification", reason="telegram_delivery", result="success" if success else "failed")
