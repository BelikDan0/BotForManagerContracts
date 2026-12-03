from __future__ import annotations

import re
import asyncio
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from docx import Document
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from src.models import AccountingDocument, Contract, ContractService, Project, UserRole
from src.services.access import active_user_for_update
from src.services.audit import add_audit


PLACEHOLDER = re.compile(r"{{\s*([a-zA-Z0-9_.]+)\s*}}")


class DocumentPreparationError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedDocument:
    template_name: str
    values: dict[str, str]


def _format(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, Decimal):
        return f"{value:,.2f}".replace(",", " ")
    return str(value)


def _bank(values: dict[str, Any] | None, key: str) -> str:
    return _format((values or {}).get(key))


def _flatten(prefix: str, source: dict[str, Any] | None, target: dict[str, str]) -> None:
    for key, value in (source or {}).items():
        field = f"{prefix}.{key}"
        if isinstance(value, dict):
            _flatten(field, value, target)
        elif isinstance(value, list):
            target[field] = "\n".join(_format(item) for item in value)
        else:
            target[field] = _format(value)


async def prepare_document_context(
    session: AsyncSession,
    *,
    contract_id: int,
    accounting_document_id: int | None = None,
) -> PreparedDocument:
    contract = await session.scalar(
        select(Contract).where(Contract.id == contract_id).options(
            selectinload(Contract.project).selectinload(Project.brand),
            selectinload(Contract.executor_legal_entity),
            selectinload(Contract.services).selectinload(ContractService.offering),
        )
    )
    if contract is None:
        raise DocumentPreparationError("Договор не найден")
    if contract.executor_legal_entity is None:
        raise DocumentPreparationError("Для договора не задано юридическое лицо исполнителя")

    client = contract.project
    executor = contract.executor_legal_entity
    contract_services = sorted(contract.services, key=lambda item: (item.offering.name, item.id))
    services = "; ".join(item.offering.name for item in contract_services)
    values = {
        "contract.number": _format(contract.contract_number),
        "contract.date": _format(contract.agreement_date or contract.start_date),
        "contract.start_date": _format(contract.start_date),
        "contract.end_date": _format(contract.end_date),
        "contract.subject": _format(contract.subject or services),
        "contract.total_amount": _format(contract.total_amount),
        "contract.currency": _format(contract.currency),
        "services.names": services,
        "brand.name": _format(client.brand.name),
        "client.name": _format(client.legal_entity_name),
        "client.inn": _format(client.inn),
        "client.kpp": _format(client.kpp),
        "client.ogrn": _format(client.ogrn),
        "client.address": _format(client.address),
        "client.signer_name": _format(client.signer_name),
        "client.signer_position": _format(client.signer_position),
        "client.signer_basis": _format(client.signer_basis),
        "client.phone": _format(client.phone),
        "client.email": _format(client.email),
        "client.bank_name": _bank(client.bank_details, "bank_name"),
        "client.account": _bank(client.bank_details, "account"),
        "client.correspondent_account": _bank(client.bank_details, "correspondent_account"),
        "client.bik": _bank(client.bank_details, "bik"),
        "executor.name": _format(executor.name),
        "executor.inn": _format(executor.inn),
        "executor.kpp": _format(executor.kpp),
        "executor.ogrn": _format(executor.ogrn),
        "executor.address": _format(executor.address),
        "executor.signer_name": _format(executor.signer_name),
        "executor.signer_position": _format(executor.signer_position),
        "executor.signer_basis": _format(executor.signer_basis),
        "executor.phone": _format(executor.phone),
        "executor.email": _format(executor.email),
        "executor.bank_name": _bank(executor.bank_details, "bank_name"),
        "executor.account": _bank(executor.bank_details, "account"),
        "executor.correspondent_account": _bank(executor.bank_details, "correspondent_account"),
        "executor.bik": _bank(executor.bank_details, "bik"),
    }
    _flatten("terms", contract.terms_json, values)
    for index, service in enumerate(contract_services, start=1):
        values.update({
            f"service.{index}.name": service.offering.name,
            f"service.{index}.amount": _format(service.amount),
            f"service.{index}.currency": service.currency,
            f"service.{index}.billing_type": service.billing_type.value,
        })
        _flatten(f"service.{index}", service.scope_json, values)

    template_name = contract.template_name or "contract.docx"
    if accounting_document_id is not None:
        accounting_document = await session.get(AccountingDocument, accounting_document_id)
        if accounting_document is None or accounting_document.contract_id != contract.id:
            raise DocumentPreparationError("Бухгалтерский документ не найден для этого договора")
        values.update({
            "document.number": _format(accounting_document.number),
            "document.period_start": _format(accounting_document.period_start),
            "document.amount": _format(accounting_document.amount),
            "document.type": accounting_document.document_type.value,
        })
        template_name = f"{accounting_document.document_type.value}.docx"
    return PreparedDocument(template_name=template_name, values=values)


def _replace_paragraph(paragraph, values: dict[str, str], missing: set[str], require_nonempty: bool = False) -> None:
    text = "".join(run.text for run in paragraph.runs)
    if "{{" not in text:
        return

    for match in reversed(list(PLACEHOLDER.finditer(text))):
        key = match.group(1)
        if key not in values or (require_nonempty and not values[key].strip()):
            missing.add(key)
            continue
        # Work backwards so preceding offsets stay valid, keeping surrounding
        # run formatting and formatting of the first placeholder character.
        offset = 0
        affected = []
        for run in paragraph.runs:
            end = offset + len(run.text)
            if offset < match.end() and end > match.start():
                affected.append((run, offset))
            offset = end
        if not affected:
            continue
        first, first_offset = affected[0]
        last, last_offset = affected[-1]
        prefix = first.text[:match.start() - first_offset]
        suffix = last.text[match.end() - last_offset:]
        first.text = prefix + values[key] + (suffix if first is last else "")
        if first is not last:
            for run, _ in affected[1:-1]:
                run.text = ""
            last.text = suffix


def render_docx_template(
    template_path: str | Path,
    output_path: str | Path,
    values: dict[str, str],
    *,
    require_nonempty: bool = False,
) -> Path:
    """Render placeholders even when Word split them across multiple text runs."""
    template = Path(template_path)
    output = Path(output_path)
    if template.suffix.lower() != ".docx" or output.suffix.lower() != ".docx":
        raise DocumentPreparationError("Шаблон и результат должны иметь формат DOCX")
    document = Document(template)
    missing: set[str] = set()

    def process(container) -> None:
        for paragraph in container.paragraphs:
            _replace_paragraph(paragraph, values, missing, require_nonempty)
        for table in container.tables:
            for row in table.rows:
                for cell in row.cells:
                    process(cell)

    process(document)
    for section in document.sections:
        process(section.header)
        process(section.footer)
    if missing:
        raise DocumentPreparationError(f"Нет значений для полей шаблона: {', '.join(sorted(missing))}")
    output.parent.mkdir(parents=True, exist_ok=True)
    document.save(output)
    return output


class DocumentPreparationService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        template_root: str | Path,
        output_root: str | Path,
    ) -> None:
        self.sessions = sessions
        self.template_root = Path(template_root).resolve()
        self.output_root = Path(output_root).resolve()

    async def render(
        self,
        *,
        actor_telegram_id: int,
        contract_id: int,
        accounting_document_id: int | None = None,
    ) -> Path | None:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, actor_telegram_id)
            allowed = actor is not None and actor.role in (UserRole.OWNER, UserRole.PM)
            if actor is not None and actor.role == UserRole.SALES:
                allowed = bool(await session.scalar(
                    select(Contract.id).join(Project).where(
                        Contract.id == contract_id,
                        Project.assigned_sales_id == actor.id,
                    )
                ))
            if not allowed:
                add_audit(
                    session, actor=actor, actor_telegram_id=actor_telegram_id,
                    target_entity="contracts", target_id=contract_id,
                    action="prepare_document", reason="insufficient_access", result="denied",
                )
                return None

            prepared = await prepare_document_context(
                session, contract_id=contract_id,
                accounting_document_id=accounting_document_id,
            )
            template = (self.template_root / prepared.template_name).resolve()
            if not template.is_relative_to(self.template_root):
                raise DocumentPreparationError("Имя шаблона выходит за пределы каталога шаблонов")
            output = self.output_root / f"{contract_id}-{uuid4().hex}.docx"
            await asyncio.to_thread(render_docx_template, template, output, prepared.values)
            add_audit(
                session, actor=actor, actor_telegram_id=actor_telegram_id,
                target_entity="contracts", target_id=contract_id,
                action="prepare_document", reason="template_render", result="success",
            )
            return output
