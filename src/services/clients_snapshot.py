"""Presentation DTOs for Clients/Archive from the same read-only DB snapshot."""
from collections import defaultdict
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.integrations.clients_categories import service_category
from src.integrations.registry_presentation import DOCUMENT_STATES, overview_status

from src.models import (
    AccountingDocument, BillingType, Brand, Contract, ContractService, ContractStatus,
    DocType, InvoiceAndPayment, Obligation, PaymentRecordStatus, PaymentAllocation, Project,
    RegistryContractStatus, ServiceOffering, User, UserRole, WorkStatus,
)


def _staff(user: User | None, *, sales: bool = False, assigned_sales_id: int | None = None) -> str:
    if user is None or not user.is_active or user.role == UserRole.DISABLED:
        return "Не назначен"
    if sales and user.role != UserRole.SALES:
        return "Не назначен"
    if not sales and user.role == UserRole.SALES and user.id != assigned_sales_id:
        return "Не назначен"
    return user.full_name


async def clients_snapshot(session: AsyncSession, confirmed: Any) -> dict[str, list[dict[str, Any]]]:
    """No names, assignments, activity or document states are inferred by AI."""
    manager, specialist = aliased(User, name="overview_manager"), aliased(User, name="overview_specialist")
    query = select(Contract, Project, Brand, ContractService, ServiceOffering, manager, specialist).select_from(Contract).join(
        Project, Contract.project_id == Project.id,
    ).join(Brand, Project.brand_id == Brand.id).outerjoin(
        ContractService, ContractService.contract_id == Contract.id,
    ).outerjoin(ServiceOffering, ContractService.service_offering_id == ServiceOffering.id).outerjoin(
        manager, Project.assigned_sales_id == manager.id,
    ).outerjoin(specialist, ContractService.responsible_user_id == specialist.id).where(
        Contract.id.in_(confirmed), Contract.doc_type == DocType.CONTRACT,
        Contract.status != ContractStatus.SUPERSEDED,
    ).order_by(Contract.id, ContractService.id)
    rows = (await session.execute(query)).all()
    documents = defaultdict(list)
    for document in (await session.scalars(select(AccountingDocument).where(
        AccountingDocument.contract_id.in_(confirmed),
    ).order_by(AccountingDocument.period_start, AccountingDocument.id))).all():
        documents[document.contract_id].append({
            "period_start": document.period_start.isoformat(), "number": document.number,
            "document_type": document.document_type.value, "status": document.status.value,
        })
    last_payments = dict((await session.execute(select(
        Obligation.contract_id, func.max(InvoiceAndPayment.payment_date),
    ).join(InvoiceAndPayment, InvoiceAndPayment.obligation_id == Obligation.id).where(
        Obligation.contract_id.in_(confirmed), InvoiceAndPayment.status == PaymentRecordStatus.CONFIRMED,
        InvoiceAndPayment.ledger_version == 0,
    ).group_by(Obligation.contract_id))).all())
    from src.services.payment_ledger import allocation_net
    # Modern split receipts can have parts in several contracts. Fully returned parts are historical only.
    normalized_dates = (await session.execute(select(Obligation.contract_id,func.max(InvoiceAndPayment.payment_date))
        .select_from(PaymentAllocation).join(InvoiceAndPayment,InvoiceAndPayment.id==PaymentAllocation.payment_id)
        .join(Obligation,Obligation.id==PaymentAllocation.obligation_id).where(Obligation.contract_id.in_(confirmed),
            allocation_net()>0).group_by(Obligation.contract_id))).all()
    for contract_id,day in normalized_dates:
        last_payments[contract_id] = max(filter(None,(last_payments.get(contract_id),day)),default=None)
    result: dict[str, list[dict[str, Any]]] = {"Клиенты": [], "Архив": []}
    for contract, project, brand, service, offering, assigned_manager, assigned_specialist in rows:
        currency = service.currency if service else contract.currency
        if currency != "RUB":
            raise ValueError("Сводка с заголовком ₽ поддерживает только RUB; другие валюты доступны в основных вкладках")
        archived = project.work_status == WorkStatus.COMPLETED or contract.registry_status == RegistryContractStatus.ARCHIVED
        status = overview_status(project.work_status.value, contract.registry_status.value)
        manager_name = _staff(assigned_manager, sales=True)
        specialist_name = _staff(assigned_specialist, assigned_sales_id=project.assigned_sales_id)
        # Historical imported labels are not assignments and cannot grant access.
        if project.assigned_sales_id is None and service and service.account_manager_name:
            manager_name = service.account_manager_name + " (не привязан к сотруднику)"
        if service and service.responsible_user_id is None and service.specialist_name:
            specialist_name = service.specialist_name + " (не привязан к сотруднику)"
        service_name = offering.name if offering else contract.subject or "Услуга не уточнена"
        scope = service.scope_json if service and isinstance(service.scope_json, dict) else {}
        if scope.get("recurring_amount"):
            service_name += f" (первый период; далее {scope['recurring_amount']} ₽/мес.)"
        elif service and service.billing_type == BillingType.ONE_TIME:
            service_name += " (разово)"
        direction = offering.direction.value if offering else (contract.terms_json or {}).get("direction", "Не указано")
        details = (contract.terms_json or {}).get("template_details") or {}
        address = details.get("object_address") if isinstance(details, dict) else None
        if not address:
            address = project.address
            if address and contract.source_system == "contract_wizard":
                address = "Юридический адрес: " + address
        signer = project.signer_name
        if signer and contract.source_system == "contract_wizard":
            signer = "Подписант: " + signer
        record = {
            "id": f"service:{service.id}" if service else f"contract:{contract.id}",
            "project_id": project.id, "contract_id": contract.id,
            "service_id": service.id if service else None,
            "document_status": DOCUMENT_STATES[contract.status.value],
            "client": brand.name, "legal_entity_name": project.legal_entity_name,
            "service_name": service_name, "amount": service.amount if service else contract.total_amount,
            "agreement_date": contract.agreement_date, "contract_number": contract.contract_number,
            "status": status, "manager": manager_name, "specialist": specialist_name,
            "responsible": f"Менеджер: {manager_name}; исполнитель: {specialist_name}",
            "asana_url": contract.asana_url, "work_group_url": contract.work_group_url,
            "address": address, "signer_name": signer, "inn": project.inn,
            "direction": direction, "start_date": contract.start_date, "end_date": contract.end_date,
            "last_payment_date": last_payments.get(contract.id) or contract.last_payment_date,
            "documents": documents[contract.id],
            "category": service_category(offering.name if offering else contract.subject or "",
                                         (contract.terms_json or {}).get("template_profile")),
        }
        result["Архив" if archived else "Клиенты"].append(record)
    return result
