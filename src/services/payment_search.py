"""Only the part of a receipt belonging to the scoped contract can leave SQL."""
from sqlalchemy import func, select, union_all
from src.models import (Brand, Contract, InvoiceAndPayment, Obligation, PaymentAllocation, PaymentRecordStatus,
    Project)
from src.services.payment_ledger import allocation_balances
from src.services.assistant import AssistantAnswer


def scoped_payment_statement(filters,common,query,range_filters):
    balances = allocation_balances()
    normalized = select(balances.c.payment_id.label('payment_id'),Obligation.contract_id.label('contract_id'),
        func.sum(balances.c.amount).label('gross'),func.sum(balances.c.net).label('net')).select_from(balances)
    normalized = normalized.join(Obligation,Obligation.id==balances.c.obligation_id).group_by(balances.c.payment_id,Obligation.contract_id)
    legacy = select(InvoiceAndPayment.id.label('payment_id'),Obligation.contract_id.label('contract_id'),
        InvoiceAndPayment.amount.label('gross'),InvoiceAndPayment.amount.label('net')).select_from(InvoiceAndPayment)
    legacy = legacy.join(Obligation,Obligation.id==InvoiceAndPayment.obligation_id).where(
        InvoiceAndPayment.ledger_version==0,InvoiceAndPayment.status==PaymentRecordStatus.CONFIRMED)
    history = union_all(normalized,legacy).subquery('contract_receipt_parts')
    stmt = select(InvoiceAndPayment.id,InvoiceAndPayment.currency,InvoiceAndPayment.payment_date,InvoiceAndPayment.status,
        Project,Brand.name,Contract.contract_number,history.c.gross,history.c.net).select_from(InvoiceAndPayment)
    stmt = stmt.join(history,history.c.payment_id==InvoiceAndPayment.id).join(Contract,Contract.id==history.c.contract_id)
    stmt = stmt.join(Project,Project.id==Contract.project_id).join(Brand,Brand.id==Project.brand_id).where(*filters,*common,
        InvoiceAndPayment.status.in_((PaymentRecordStatus.CONFIRMED,PaymentRecordStatus.REFUNDED)),
        *range_filters(query,history.c.net,InvoiceAndPayment.payment_date))
    if query.status:
        stmt = stmt.where(InvoiceAndPayment.status==query.status)
    return stmt.order_by(InvoiceAndPayment.id.desc(),Contract.id).limit(6).with_for_update(of=(Project,InvoiceAndPayment))


async def search_payments(session,query,filters,common,range_filters):
    rows = (await session.execute(scoped_payment_statement(filters,common,query,range_filters))).all()
    if not rows:
        return AssistantAnswer('По этому запросу поступлений не найдено среди доступных вам данных.')
    blocks=[]
    for payment_id,currency,day,status,project,brand,number,gross,net in rows[:5]:
        blocks.append(f'{project.legal_entity_name} · {brand} · проект ID {project.id}\n'
            f'Поступление ID {payment_id} · договор № {number}\nДата: {day}; статус: {status.value}\n'
            f'Часть по этому договору: {gross:.2f} {currency}; возвращено: {gross-net:.2f} {currency}; '
            f'осталось в оплате: {net:.2f} {currency}')
    if len(rows)>5:
        blocks.append('Показаны первые 5 частей поступлений. Уточните договор или компанию.')
    blocks.append('Источник: учёт доступных договоров. Части по другим проектам и общая сумма составного перевода не показываются.')
    ids={r[4].id for r in rows}
    return AssistantAnswer('\n\n'.join(blocks),next(iter(ids)) if len(ids)==1 else None)
