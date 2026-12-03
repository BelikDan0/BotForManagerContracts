from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.integrations.client_registry import RegistryRow, RegistryValidationError, read_client_registry
from src.models import (
    AccountingDocument, AccountingDocumentStatus, Brand, Contract, ContractService,
    ContractStatus, Direction, DocType, Project, RegistryContractStatus,
    ServiceOffering, UserRole, WorkStatus,
    User,
)
from .access import active_user_for_update
from .audit import add_audit


@dataclass(frozen=True)
class SyncResult:
    rows: int
    brands_created: int
    projects_created: int
    contracts_created: int
    records_updated: int


def _work_status(status: RegistryContractStatus) -> WorkStatus:
    return {
        RegistryContractStatus.ACTIVE: WorkStatus.ACTIVE,
        RegistryContractStatus.PAUSED: WorkStatus.PAUSED,
        RegistryContractStatus.ARCHIVED: WorkStatus.COMPLETED,
    }[status]


def _document_status(value: str) -> AccountingDocumentStatus:
    normalized = value.casefold()
    if any(token in normalized for token in ("подпис", "эдо принят")):
        return AccountingDocumentStatus.SIGNED
    if any(token in normalized for token in ("выстав", "отправ", "номер")):
        return AccountingDocumentStatus.ISSUED
    return AccountingDocumentStatus.PREPARED


def _document_number(value: str) -> str | None:
    return value[:100] if len(value) <= 100 and re.search(r"\d", value) else None


class ClientRegistrySyncService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def sync_xlsx(
        self,
        *,
        actor_telegram_id: int,
        path: str | Path,
        service_directions: Mapping[str, Direction],
    ) -> SyncResult:
        try:
            return await self._sync_xlsx(
                actor_telegram_id=actor_telegram_id,
                path=path,
                service_directions=service_directions,
            )
        except Exception as error:
            try:
                async with self.sessions.begin() as session:
                    actor = await session.scalar(
                        select(User).where(User.telegram_id == actor_telegram_id)
                    )
                    add_audit(
                        session, actor=actor, actor_telegram_id=actor_telegram_id,
                        target_entity="client_registry", target_id=None, action="sync",
                        reason=type(error).__name__[:255], result="failed",
                    )
            except Exception:
                pass
            raise

    async def _sync_xlsx(
        self,
        *,
        actor_telegram_id: int,
        path: str | Path,
        service_directions: Mapping[str, Direction],
    ) -> SyncResult:
        rows = read_client_registry(path, service_directions=service_directions)
        counts = {"brands": 0, "projects": 0, "contracts": 0, "updated": 0}
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, actor_telegram_id)
            if actor is None or actor.role != UserRole.OWNER:
                add_audit(
                    session, actor=actor, actor_telegram_id=actor_telegram_id,
                    target_entity="client_registry", target_id=None,
                    action="sync", reason="owner_role_required", result="denied",
                )
                return SyncResult(len(rows), 0, 0, 0, 0)

            for row in rows:
                await self._sync_row(session, actor, actor_telegram_id, row, counts)
            statuses_by_inn: dict[str, set[RegistryContractStatus]] = {}
            for row in rows:
                statuses_by_inn.setdefault(row.inn, set()).add(row.status)
            for inn, statuses in statuses_by_inn.items():
                project = await session.scalar(select(Project).where(Project.inn == inn).with_for_update())
                if project is None:
                    continue
                if RegistryContractStatus.ACTIVE in statuses:
                    aggregate_status = WorkStatus.ACTIVE
                elif RegistryContractStatus.PAUSED in statuses:
                    aggregate_status = WorkStatus.PAUSED
                else:
                    aggregate_status = WorkStatus.COMPLETED
                if project.work_status != aggregate_status:
                    project.work_status = aggregate_status
                    add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                              target_entity="projects", target_id=project.id,
                              action="registry_status_aggregate", reason="contract_statuses",
                              result="success")
            add_audit(
                session, actor=actor, actor_telegram_id=actor_telegram_id,
                target_entity="client_registry", target_id=None, action="sync",
                reason=(f"rows={len(rows)};brands={counts['brands']};projects={counts['projects']};"
                        f"contracts={counts['contracts']};updated={counts['updated']}"),
                result="success",
            )
        return SyncResult(
            len(rows), counts["brands"], counts["projects"],
            counts["contracts"], counts["updated"],
        )

    async def _sync_row(
        self, session: AsyncSession, actor, actor_telegram_id: int,
        row: RegistryRow, counts: dict[str, int],
    ) -> None:
        brand = await session.scalar(select(Brand).where(Brand.name == row.brand_name).with_for_update())
        if brand is None:
            brand = Brand(name=row.brand_name, direction=None)
            session.add(brand)
            await session.flush()
            counts["brands"] += 1
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="brands", target_id=brand.id, action="registry_create",
                      reason="xlsx_sync", result="success")

        project = await session.scalar(select(Project).where(Project.inn == row.inn).with_for_update())
        if project is None:
            project = Project(
                brand_id=brand.id, legal_entity_name=row.legal_entity_name, inn=row.inn,
                address=row.address, signer_name=row.signer_name,
                work_status=_work_status(row.status), source_system="clients_registry",
                source_record_key=f"clients_registry:{row.inn}",
            )
            session.add(project)
            await session.flush()
            counts["projects"] += 1
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="projects", target_id=project.id, action="registry_create",
                      reason="xlsx_sync", result="success")
        else:
            project.brand_id = brand.id
            project.legal_entity_name = row.legal_entity_name
            project.address = row.address
            project.signer_name = row.signer_name
            project.source_system = project.source_system or "clients_registry"
            project.source_record_key = project.source_record_key or f"clients_registry:{row.inn}"
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="projects", target_id=project.id, action="registry_update",
                      reason="xlsx_sync", result="success")

        contract = await session.scalar(
            select(Contract).where(Contract.source_record_key == row.source_key).with_for_update()
        )
        if contract is None:
            contract = await session.scalar(
                select(Contract).where(
                    Contract.project_id == project.id,
                    Contract.contract_number == row.contract_number,
                    Contract.version == 1,
                ).with_for_update()
            )
        if contract is not None and contract.project_id != project.id:
            raise RegistryValidationError("Договор из реестра связан с другим юридическим лицом")
        if contract is not None and contract.source_record_key not in (None, row.source_key):
            raise RegistryValidationError("Существующий договор имеет другой ключ источника")
        if contract is None:
            contract = Contract(
                project_id=project.id, contract_number=row.contract_number, version=1,
                doc_type=DocType.CONTRACT, status=ContractStatus.SIGNED,
                total_amount=row.amount, currency="RUB", start_date=row.agreement_date,
                end_date=row.end_date, agreement_date=row.agreement_date,
                last_payment_date=row.last_payment_date, created_by=actor.id,
                registry_status=row.status, asana_url=row.asana_url,
                work_group_url=row.work_group_url, source_system="clients_registry",
                source_record_key=row.source_key, subject=row.service_name,
            )
            session.add(contract)
            await session.flush()
            counts["contracts"] += 1
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="contracts", target_id=contract.id, action="registry_create",
                      reason="xlsx_sync", result="success")
        else:
            contract.total_amount = row.amount
            contract.start_date = row.agreement_date
            contract.agreement_date = row.agreement_date
            contract.end_date = row.end_date
            contract.last_payment_date = row.last_payment_date
            contract.registry_status = row.status
            contract.asana_url = row.asana_url
            contract.work_group_url = row.work_group_url
            contract.source_system = "clients_registry"
            contract.source_record_key = row.source_key
            contract.subject = row.service_name
            counts["updated"] += 1
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="contracts", target_id=contract.id, action="registry_update",
                      reason="xlsx_sync", result="success")

        offering = await session.scalar(
            select(ServiceOffering).where(
                ServiceOffering.direction == row.direction,
                ServiceOffering.name == row.service_name,
            ).with_for_update()
        )
        if offering is None:
            offering = ServiceOffering(
                direction=row.direction, name=row.service_name,
                default_billing_type=row.billing_type,
            )
            session.add(offering)
            await session.flush()
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="service_offerings", target_id=offering.id,
                      action="registry_create", reason="xlsx_sync", result="success")
        elif offering.default_billing_type != row.billing_type:
            offering.default_billing_type = row.billing_type
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="service_offerings", target_id=offering.id,
                      action="registry_update", reason="xlsx_sync", result="success")

        contract_service = await session.scalar(
            select(ContractService).where(
                ContractService.contract_id == contract.id,
                ContractService.service_offering_id == offering.id,
            ).with_for_update()
        )
        if contract_service is None:
            contract_service = ContractService(
                contract_id=contract.id, service_offering_id=offering.id,
                amount=row.amount, billing_type=row.billing_type,
                account_manager_name=row.account_manager_name,
                specialist_name=row.specialist_name,
            )
            session.add(contract_service)
            await session.flush()
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="contract_services", target_id=contract_service.id,
                      action="registry_create", reason="xlsx_sync", result="success")
        else:
            contract_service.amount = row.amount
            contract_service.billing_type = row.billing_type
            contract_service.account_manager_name = row.account_manager_name
            contract_service.specialist_name = row.specialist_name
            add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                      target_entity="contract_services", target_id=contract_service.id,
                      action="registry_update", reason="xlsx_sync", result="success")

        for source_document in row.documents:
            document = await session.scalar(
                select(AccountingDocument).where(
                    AccountingDocument.contract_id == contract.id,
                    AccountingDocument.document_type == source_document.document_type,
                    AccountingDocument.period_start == source_document.period_start,
                    AccountingDocument.obligation_id.is_(None),
                ).with_for_update()
            )
            if document is None:
                document = AccountingDocument(
                    contract_id=contract.id, document_type=source_document.document_type,
                    period_start=source_document.period_start, amount=row.amount,
                    status=_document_status(source_document.source_value),
                    number=_document_number(source_document.source_value),
                    source_value=source_document.source_value[:255],
                )
                session.add(document)
                await session.flush()
                add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                          target_entity="accounting_documents", target_id=document.id,
                          action="registry_create", reason="xlsx_sync", result="success")
            else:
                document.amount = row.amount
                document.status = _document_status(source_document.source_value)
                document.number = _document_number(source_document.source_value)
                document.source_value = source_document.source_value[:255]
                add_audit(session, actor=actor, actor_telegram_id=actor_telegram_id,
                          target_entity="accounting_documents", target_id=document.id,
                          action="registry_update", reason="xlsx_sync", result="success")
