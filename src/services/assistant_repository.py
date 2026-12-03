"""Scoped SQL queries and literal source excerpts for the Telegram assistant."""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import Numeric, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.integrations.assistant_query import AssistantQuery
from src.integrations.contract_terms import find_contract_excerpts
from src.integrations.financial_plan import EVENT_LABELS, DAY_LABELS
from src.models import (
    AccountingDocument, AccountingDocumentType, Addendum, Brand, Contract, ContractService,
    ContractStatus, Direction, DocType, InvoiceAndPayment, Obligation,
    PaymentRecordStatus, Project, ServiceOffering, UserRole,
    SignedSubmission,
)
from src.services.access import active_user_for_update, visible_projects
from src.services.assistant import AssistantAnswer
from src.services.audit import add_audit
from src.integrations.document_workflow import file_hash

LABELS = {
    "legal_entity_name": "Юрлицо", "inn": "ИНН", "kpp": "КПП", "ogrn": "ОГРН",
    "address": "Адрес", "phone": "Телефон", "email": "Email", "signer_name": "Подписант",
    "signer_position": "Должность", "signer_basis": "Основание полномочий",
    "work_status": "Рабочий статус", "payment_status": "Платёжный статус",
}
BANK_LABELS = {"bank_name": "Банк", "account": "Расчётный счёт",
               "correspondent_account": "Корреспондентский счёт", "bik": "БИК"}


def _format(value: Any) -> str:
    if value is None:
        return "не указано"
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, Decimal):
        return format(value, ".2f")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    return str(value)


def _like(column: Any, value: str) -> Any:
    """A literal substring, not user-supplied LIKE wildcards."""
    value = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike("%" + value + "%", escape="\\")


def project_filters(query: AssistantQuery, *, schedule: bool = False) -> list[Any]:
    """Compose only parameterized predicates over the allowlisted ORM columns."""
    filters = []
    for value, column in ((query.company, Project.legal_entity_name), (query.brand, Brand.name)):
        if value:
            filters.append(_like(column, value))
    if query.inn:
        filters.append(Project.inn == query.inn)
    if query.project_id:
        filters.append(Project.id == query.project_id)
    if query.work_status:
        filters.append(Project.work_status == query.work_status)
    if query.payment_status and not schedule:
        filters.append(Project.payment_status == query.payment_status)
    return filters


def contract_filters(query: AssistantQuery) -> list[Any]:
    filters = []
    if query.contract_status:
        filters.append(Contract.status == query.contract_status)
    if query.contract_id:
        filters.append(Contract.id == query.contract_id)
    if query.contract_number:
        filters.append(Contract.contract_number == query.contract_number)
    if query.service:
        filters.append(or_(
            _like(Contract.subject, query.service),
            Contract.services.any(ContractService.offering.has(_like(ServiceOffering.name, query.service))),
        ))
    if query.direction:
        filters.append(or_(
            Contract.terms_json["direction"].as_string() == query.direction,
            Contract.services.any(ContractService.offering.has(ServiceOffering.direction == Direction(query.direction))),
        ))
    return filters


def range_filters(query: AssistantQuery, amount: Any, when: Any) -> list[Any]:
    filters = []
    for value, expression in ((query.amount_min, lambda v: amount >= v),
                              (query.amount_max, lambda v: amount <= v),
                              (query.date_from, lambda v: when >= v),
                              (query.date_to, lambda v: when <= v)):
        if value is not None:
            filters.append(expression(value))
    return filters


PAYMENT_STATE_LABELS = {'paid': 'Полностью оплаченные', 'partial': 'Частично оплаченные',
                        'unpaid': 'Без учтённых оплат', 'outstanding': 'С неоплаченным остатком',
                        'debt': 'С просроченной задолженностью'}


def payment_summary(model, today):
    """Correlated financial facts, independent of the project's global status."""
    invoice = model is AccountingDocument
    relation = Obligation.id == AccountingDocument.obligation_id if invoice else Obligation.contract_id == Contract.id
    outer = (AccountingDocument, Contract) if invoice else (Contract,)
    due = case((Obligation.id.is_not(None), AccountingDocument.amount), else_=0) if invoice else Obligation.amount_due
    if invoice:
        baseline = func.coalesce(AccountingDocument.snapshot_json['amount_paid_at_issue'].as_string().cast(Numeric(18, 2)), 0)
        from src.models import PaymentAllocation
        from src.services.payment_ledger import allocation_balances
        ledger = allocation_balances()
        explicit = select(func.coalesce(func.sum(ledger.c.net),0)).where(
            ledger.c.invoice_id==AccountingDocument.id).correlate(AccountingDocument).scalar_subquery()
        tracked = select(PaymentAllocation.id).where(PaymentAllocation.invoice_id==AccountingDocument.id).correlate(AccountingDocument).exists()
        paid = func.least(due, func.greatest(case((tracked,explicit),else_=Obligation.amount_paid-baseline),0))
    else:
        paid = func.least(Obligation.amount_paid, due)
    outstanding = func.greatest(due-paid, 0)
    debt = case((Obligation.due_date < today, outstanding), else_=0)
    def total(expression):
        if invoice:
            # The invoice has exactly one obligation; avoid putting correlated ledger subqueries inside SUM.
            return func.coalesce(select(expression).where(relation).correlate(*outer).scalar_subquery(),0)
        return select(func.coalesce(func.sum(expression), 0)).where(relation).correlate(*outer).scalar_subquery()
    present = select(Obligation.id).where(relation, Obligation.amount_due > 0).correlate(*outer).exists()
    mismatch = select(Obligation.id).where(relation, Obligation.currency != Contract.currency).correlate(*outer).exists()
    return {'due': total(due), 'paid': total(paid), 'outstanding': total(outstanding), 'debt': total(debt),
            'valid': and_(present, ~mismatch)}


def payment_predicate(state, summary):
    tests = {
        'paid': summary['outstanding'] <= 0,
        'partial': and_(summary['paid'] > 0, summary['outstanding'] > 0),
        'unpaid': and_(summary['paid'] <= 0, summary['outstanding'] > 0),
        'outstanding': summary['outstanding'] > 0,
        'debt': summary['debt'] > 0,
    }
    return and_(summary['valid'], tests[state])


class AssistantRepository:
    """Every result is scoped in SQL; no DB data is sent to the language model."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], *,
                 storage_root: Path, read_document: Callable[[Path], str]) -> None:
        self.sessions = sessions
        self.storage_root = storage_root.resolve()
        self.read_document = read_document

    async def authorize(self, telegram_id: int, *, private: bool) -> bool:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            allowed = bool(private and actor and actor.role in (UserRole.OWNER, UserRole.PM, UserRole.SALES))
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="assistant_search", target_id=None, action="assistant_requested",
                      reason="private_staff" if allowed else "insufficient_access",
                      result="allowed" if allowed else "denied")
        return allowed

    async def failure(self, telegram_id: int) -> None:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="assistant_search", target_id=None, action="assistant_search",
                      reason="query_processing_failed", result="failed")

    async def search(self, telegram_id: int, query: AssistantQuery) -> AssistantAnswer:
        """Recheck current role and assignments after the model request completes."""
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            if actor is None or actor.role not in (UserRole.OWNER, UserRole.PM, UserRole.SALES):
                add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                          target_entity="assistant_search", target_id=None, action="assistant_search",
                          reason="access_revoked", result="denied")
                return AssistantAnswer("Доступ запрещён.")
            if query.intent == "create_contract":
                allowed = actor.role == UserRole.OWNER
                answer = AssistantAnswer(
                    "Для добавления договора откройте мастер: проверьте реквизиты и подтвердите условия."
                    if allowed else "Создание договора сейчас доступно собственнику. Поиск по вашим проектам доступен здесь.",
                    create_contract=allowed,
                )
            elif query.intent == "unsupported":
                answer = AssistantAnswer(
                    "Уточните, что найти: реквизиты компании, проекты, договоры, услуги, счета, поступления, "
                    "график оплат или условия договора. Например: «Дай ИНН компании Ромашка»."
                )
            else:
                scope = Project.id.in_(visible_projects(actor).with_only_columns(Project.id))
                answer = await self._search(session, query, scope)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="assistant_search", target_id=answer.project_id,
                      action="assistant_search", reason=f"intent={query.intent};scoped_query",
                      result="denied" if query.intent == "create_contract" and not answer.create_contract else "success")
        return answer

    async def _search(self, session: AsyncSession, query: AssistantQuery, scope: Any) -> AssistantAnswer:
        filters = [scope, *project_filters(query, schedule=query.intent == "schedule")]
        common = contract_filters(query)
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()

        if query.intent == "payments":
            from src.services.payment_search import search_payments
            return await search_payments(session, query, filters, common, range_filters)

        if query.intent in {"requisites", "projects"}:
            if common or any(value is not None for value in (query.amount_min, query.amount_max, query.date_from, query.date_to)):
                filters.append(select(Contract.id).where(
                    Contract.project_id == Project.id, *common,
                    *range_filters(query, Contract.total_amount, Contract.start_date),
                ).exists())
            stmt = select(Project, Brand.name).join(Brand).where(*filters).order_by(Project.id).limit(6)
            rows = (await session.execute(stmt.with_for_update(of=Project))).all()
            if not rows:
                return AssistantAnswer("Не найдено среди доступных вам проектов. Уточните название, ИНН или ID проекта.")
            if query.intent == "requisites" and len(rows) == 1:
                project, brand = rows[0]
                lines = [f"{project.legal_entity_name} · проект ID {project.id}", f"Бренд: {brand}"]
                selected = query.fields or tuple(LABELS) + ("bank_details",)
                for field in selected:
                    if field == "bank_details":
                        bank = project.bank_details or {}
                        lines.extend(f"{label}: {_format(bank.get(key))}" for key, label in BANK_LABELS.items())
                    else:
                        lines.append(f"{LABELS[field]}: {_format(getattr(project, field))}")
                lines.append("Источник: карточка проекта в БД.")
                return AssistantAnswer("\n".join(lines), project.id)
            lines = ["Найденные проекты:"]
            for project, brand in rows[:5]:
                lines.append(f"ID {project.id} · {project.legal_entity_name} · {brand}\n"
                             f"ИНН {project.inn}; {_format(project.work_status)}; {_format(project.payment_status)}")
            if len(rows) > 5:
                lines.append("Показаны первые 5. Уточните фильтры.")
            elif query.intent == "requisites":
                lines.append("Уточните компанию: например «Реквизиты проекта ID 123».")
            return AssistantAnswer("\n\n".join(lines), rows[0][0].id if len(rows) == 1 else None)

        model, amount, when = Contract, Contract.total_amount, Contract.start_date
        if query.intent == "schedule":
            model, amount, when = Obligation, Obligation.amount_due - Obligation.amount_paid, Obligation.due_date
        elif query.intent in {"invoices", "documents"}:
            model, amount = AccountingDocument, AccountingDocument.amount
            when = func.coalesce(AccountingDocument.issued_at, AccountingDocument.period_start)
        elif query.intent == "services":
            model, amount = ContractService, ContractService.amount

        stmt = select(model, Project, Brand.name).select_from(model)
        if model is not Contract:
            stmt = stmt.join(Contract, model.contract_id == Contract.id)
        stmt = stmt.join(Project, Contract.project_id == Project.id).join(Brand)
        if query.intent == "services":
            stmt = stmt.add_columns(ServiceOffering.name, ServiceOffering.direction).join(
                ServiceOffering, ContractService.service_offering_id == ServiceOffering.id,
            )
        if model is AccountingDocument:
            stmt = stmt.add_columns(Contract.currency)
            types = [AccountingDocumentType.INVOICE] if query.intent == "invoices" else [AccountingDocumentType.ACT, AccountingDocumentType.UPD]
            filters.append(AccountingDocument.document_type.in_(types))
        if query.intent == "schedule":
            stmt = stmt.add_columns(Contract.status)
            if query.payment_status == "задолженность":
                filters.extend([amount > 0, Obligation.due_date < today, Contract.status == ContractStatus.SIGNED])
            elif query.payment_status == "ок":
                filters.append(amount <= 0)
            elif query.payment_status == "ожидает":
                filters.extend([amount > 0, Obligation.due_date >= today])
        if query.payment_state:
            summary = payment_summary(model, today)
            filters.extend([Contract.status == ContractStatus.SIGNED, Contract.doc_type == DocType.CONTRACT, payment_predicate(query.payment_state, summary)])
            if model is AccountingDocument:
                filters.extend([AccountingDocument.status.in_(['issued', 'signed']), AccountingDocument.amount > 0])
            stmt = stmt.add_columns(summary['due'], summary['paid'], summary['outstanding'], summary['debt'])
        stmt = stmt.where(*filters, *common, *range_filters(query, amount, when))
        if query.status:
            stmt = stmt.where(model.status == query.status)
        if query.intent == "conditions":
            stmt = stmt.where(Contract.status != ContractStatus.SUPERSEDED)
        rows = (await session.execute(stmt.order_by(model.id.desc()).limit(6).with_for_update(of=(Project, model)))).all()
        if not rows:
            if query.payment_state:
                entity = "договоры" if model is Contract else "счета"
                return AssistantAnswer(f"{PAYMENT_STATE_LABELS[query.payment_state]} {entity} не найдены среди доступных вам данных. "
                    "Оплата определяется по сохранённому графику подписанного договора; записи без графика/связи с этапом не считаются оплаченными автоматически.")
            return AssistantAnswer("По этому запросу ничего не найдено среди доступных вам данных. Уточните компанию или фильтры.")
        if query.intent == "conditions" and len(rows) == 1:
            contract, project, _ = rows[0]
            return await self._conditions(session, contract, project, query.topic or "оплата", today)
        blocks = []
        if query.payment_state:
            blocks.append(PAYMENT_STATE_LABELS[query.payment_state] + (" договоры:" if model is Contract else " счета:"))
        for row in rows[:5]:
            record, project, brand = row[:3]
            heading = f"{project.legal_entity_name} · {brand} · проект ID {project.id}"
            if model is Contract:
                body = (f"Договор № {record.contract_number}, ID {record.id}, версия {record.version}\n"
                        f"Статус: {_format(record.status)}; сумма: {_format(record.total_amount)} {record.currency}\n"
                        f"Срок: {_format(record.start_date)} — {_format(record.end_date)}\nУслуги: {_format(record.subject)}")
                if (record.terms_json or {}).get("demo"):
                    body += "\nУчебный черновик: в реестр Google не выгружается."
            elif model is Obligation:
                due = _format(record.due_date)
                if record.due_date is None and record.due_event:
                    due = (f"ожидается {EVENT_LABELS.get(record.due_event, record.due_event)} + "
                           f"{record.due_offset_days} {DAY_LABELS.get(record.due_day_type, '')}")
                body = (f"Обязательство ID {record.id}: {record.stage_name}\nСрок: {due}\n"
                        f"Начислено: {_format(record.amount_due)}; оплачено: {_format(record.amount_paid)}; "
                        f"остаток: {_format(record.amount_due - record.amount_paid)} {record.currency}")
                if row[3] == ContractStatus.DRAFT:
                    body += "\nПлан по черновику: договор ещё не подписан."
            elif model is AccountingDocument:
                body = (f"{_format(record.document_type)} № {_format(record.number)}, ID {record.id}\n"
                        f"Период: {_format(record.period_start)}; выставлен: {_format(record.issued_at)}\n"
                        f"Сумма: {_format(record.amount)} {row[3]}; статус: {_format(record.status)}")
            else:
                body = f"Услуга ID {record.id}: {row[3]} · {_format(row[4])}\n{_format(record.amount)} {record.currency}; {_format(record.billing_type)}"
            if query.payment_state:
                offset = 3 if model is Contract else 4
                due, paid, remaining, debt = row[offset:offset+4]
                currency = record.currency if model is Contract else row[3]
                body += (f"\nНачислено по графику: {_format(due)} {currency}" if model is Contract else f"\nСумма счёта: {_format(due)} {currency}")
                body += f"\nУчтено оплаты: {_format(paid)} {currency}; остаток: {_format(remaining)} {currency}; просрочено: {_format(debt)} {currency}"
            blocks.append(heading + "\n" + body)
        if len(rows) > 5:
            blocks.append("Показаны первые 5. Уточните фильтры.")
        if query.intent == "conditions":
            blocks.append("Найдено несколько договоров. Укажите ID договора или точный номер и компанию.")
        blocks.append("Источник: записи БД. Поступления отображаются только с привязкой к доступному обязательству."
                      if query.intent == "payments" else "Источник: записи БД.")
        if query.payment_state:
            blocks.append("Оплата рассчитана по БД для подписанных договоров. Полная оплата договора означает погашение всего сохранённого графика, включая будущие этапы; оплаченный аванс сам по себе не закрывает договор."
                          if model is Contract else "Оплата рассчитана по связанному этапу с учётом остатка на дату выставления. Счета без привязки к этапу не оцениваются как оплаченные/неоплаченные.")
        ids = {row[1].id for row in rows}
        return AssistantAnswer("\n\n".join(blocks), next(iter(ids)) if len(ids) == 1 else None)

    async def _conditions(self, session: AsyncSession, contract: Contract, project: Project,
                          topic: str, today: date) -> AssistantAnswer:
        amendments = await session.scalar(select(Contract.id).where(
            Contract.project_id == project.id, Contract.doc_type == DocType.ADDENDUM,
            Contract.status == ContractStatus.SIGNED,
            or_(Contract.effective_date.is_(None), Contract.effective_date <= today),
        ).limit(1))
        if amendments or contract.doc_type == DocType.ADDENDUM:
            return AssistantAnswer(
                "Есть допсоглашение. Автоматическое объединение его условий с основным договором пока не реализовано. "
                "Уточните действующие условия по документам; сводный ответ не сформирован.", project.id,
            )
        stored = contract.file_docx_path or contract.file_pdf_path
        signed_hash = None
        if contract.status == ContractStatus.SIGNED and contract.signed_submission_id is not None:
            signed = await session.get(SignedSubmission, contract.signed_submission_id)
            stored = signed.file_path if signed and signed.status == "accepted" and signed.contract_id == contract.id else None
            signed_hash = signed.file_sha256 if stored else None
        path = Path(stored).resolve() if stored else None
        if path is None or not path.is_relative_to(self.storage_root) or not path.is_file():
            return AssistantAnswer("Исходный файл этого договора недоступен. Точные пункты показать не удалось.", project.id)
        if signed_hash and await asyncio.to_thread(file_hash, path) != signed_hash:
            return AssistantAnswer("Подписанный файл изменился после регистрации. Ответ по нему остановлен до проверки.", project.id)
        text = await asyncio.to_thread(self.read_document, path)
        approved_addenda = list((await session.scalars(select(Addendum).where(
            Addendum.contract_id == contract.id, Addendum.approved_by.is_not(None),
            Addendum.status.in_(("scheduled", "applied", "blocked")), Addendum.effective_date <= today)
            .order_by(Addendum.sequence))).all())
        if approved_addenda:
            from src.integrations.addenda import AddendumError, effective_clause_sources
            for amendment in approved_addenda:
                signed_path = Path(amendment.signed_path).resolve() if amendment.signed_path else None
                if (signed_path is None or not signed_path.is_relative_to(self.storage_root) or not signed_path.is_file()
                    or await asyncio.to_thread(file_hash, signed_path) != amendment.signed_sha256):
                    return AssistantAnswer("Подписанный файл допсоглашения недоступен или изменён. Ответ остановлен до проверки.", project.id)
            try:
                sources = effective_clause_sources(text, [a.snapshot_json for a in approved_addenda])
            except AddendumError:
                return AssistantAnswer("Нумерация пунктов неоднозначна. Сводный ответ остановлен до ручной сверки.", project.id)
            combined = "\n\n".join(body for body, _ in sources.values())
            excerpts = find_contract_excerpts(combined, topic)
            blocks = []
            for excerpt in excerpts:
                ref = excerpt.reference.removeprefix("пункт ")
                source = sources.get(ref)
                if source is None:
                    continue
                amendment = source[1]
                if amendment:
                    blocks.append(f"Источник: допсоглашение № {amendment['number']}, редакция пункта {ref}, "
                        f"действует с {amendment['changes']['effective_date']}.\n{excerpt.text}")
                else:
                    blocks.append(f"Источник: договор № {contract.contract_number}, версия {contract.version}, "
                        f"пункт {ref} (сохранён без изменений).\n{excerpt.text}")
            return AssistantAnswer("\n\n".join(blocks) if blocks else
                "В действующих нумерованных пунктах подходящие условия не найдены. Уточните тему или номер пункта.", project.id)
        excerpts = find_contract_excerpts(text, topic)
        header = (f"Источник: договор № {contract.contract_number}, версия {contract.version}, "
                  f"дата {_format(contract.agreement_date)}, статус {_format(contract.status)}.")
        if not excerpts:
            return AssistantAnswer(header + "\nПодходящие пункты не найдены. Попробуйте уточнить тему.", project.id)
        blocks = [header] + [f"{excerpt.reference}\n{excerpt.text}" for excerpt in excerpts]
        if contract.status != ContractStatus.SIGNED:
            blocks.append("Это черновик; приведённые условия не означают подписания договора.")
        return AssistantAnswer("\n\n".join(blocks), project.id)
