"""Shared ledger reads and reconstruction of explicit legacy facts."""
from decimal import Decimal
from sqlalchemy import func, select
from src.integrations.payment_settlement import SettlementError, ZERO, legacy_allocations
from src.models import (AccountingDocument, Contract, InvoiceAndPayment, Obligation, PaymentAllocation,
    PaymentRefund, PaymentRefundLine, PaymentRecordStatus, Project)
from src.services.audit import add_audit


def allocation_net():
    refunded = select(func.coalesce(func.sum(PaymentRefundLine.amount),0)).where(
        PaymentRefundLine.allocation_id == PaymentAllocation.id).correlate(PaymentAllocation).scalar_subquery()
    return PaymentAllocation.amount-refunded


def allocation_balances():
    """A row source for aggregates: PostgreSQL forbids scalar subqueries inside SUM arguments."""
    refunds = select(PaymentRefundLine.allocation_id.label('allocation_id'),
        func.sum(PaymentRefundLine.amount).label('returned')).group_by(PaymentRefundLine.allocation_id).subquery('allocation_returns')
    return (select(PaymentAllocation.id.label('id'),PaymentAllocation.payment_id.label('payment_id'),
        PaymentAllocation.obligation_id.label('obligation_id'),PaymentAllocation.invoice_id.label('invoice_id'),
        PaymentAllocation.amount.label('amount'),(PaymentAllocation.amount-func.coalesce(refunds.c.returned,0)).label('net'))
        .outerjoin(refunds,refunds.c.allocation_id==PaymentAllocation.id).subquery('allocation_balances'))


async def lock_contracts(session, ids):
    ids = sorted(set(ids))
    project_ids = list((await session.scalars(select(Contract.project_id).where(Contract.id.in_(ids)).distinct())).all())
    projects = list((await session.scalars(select(Project).where(Project.id.in_(project_ids)).order_by(Project.id).with_for_update())).all())
    contracts = list((await session.scalars(select(Contract).where(Contract.id.in_(ids)).order_by(Contract.id).with_for_update())).all())
    stages = list((await session.scalars(select(Obligation).where(Obligation.contract_id.in_(ids)).order_by(Obligation.id).with_for_update())).all())
    return {p.id:p for p in projects},{c.id:c for c in contracts},{o.id:o for o in stages}


async def ensure_ledger(session, payment):
    if payment.ledger_version == 1:
        return
    details = payment.distribution_json or {}
    existing = await session.scalar(select(PaymentAllocation.id).where(PaymentAllocation.payment_id==payment.id).limit(1))
    if existing:
        raise SettlementError('История распределения неполна. Нужна сверка учёта перед изменениями.')
    if payment.status == PaymentRecordStatus.MANUAL_REVIEW and not details.get('allocations'):
        payment.ledger_version = 1
        return
    if payment.status != PaymentRecordStatus.CONFIRMED:
        raise SettlementError('Этот старый платёж нельзя восстановить автоматически. Нужна сверка истории.')
    rows = legacy_allocations(payment.amount,details)
    keys = [key for key,_ in rows]
    identities = (await session.execute(select(Obligation.id,Obligation.contract_id).where(Obligation.id.in_(keys)))).all()
    if {r.id for r in identities} != set(keys):
        raise SettlementError('В старом распределении есть недоступный этап. Нужна сверка истории.')
    _,contracts,stages = await lock_contracts(session,[r.contract_id for r in identities])
    for key,value in rows:
        stage = stages[key]
        if stage.amount_paid<value:
            raise SettlementError('Сохранённая оплата этапа меньше старого зачёта. Нужна сверка истории перед возвратом.')
        if stage.currency != payment.currency or details.get('contract_id') and stage.contract_id != details['contract_id']:
            raise SettlementError('Связи старого распределения не подтверждены. Нужна сверка истории.')
        invoice = await session.get(AccountingDocument,details.get('invoice_id')) if details.get('invoice_id') else None
        invoice_id = invoice.id if invoice and invoice.obligation_id==key else None
        session.add(PaymentAllocation(payment_id=payment.id,obligation_id=key,invoice_id=invoice_id,amount=value))
    payment.ledger_version = 1
    add_audit(session,actor=None,actor_telegram_id=None,target_entity='invoices_and_payments',target_id=payment.id,
        action='payment_legacy_ledger_restored',reason='explicit_balanced_facts_only;balances_unchanged',result='success')
    await session.flush()


async def ledger_state(session, payment):
    rows = list((await session.scalars(select(PaymentAllocation).where(PaymentAllocation.payment_id==payment.id)
        .order_by(PaymentAllocation.id).with_for_update())).all())
    refunds = list((await session.scalars(select(PaymentRefund).where(PaymentRefund.payment_id==payment.id).order_by(PaymentRefund.id))).all())
    returned = dict((await session.execute(select(PaymentRefundLine.allocation_id,func.sum(PaymentRefundLine.amount))
        .where(PaymentRefundLine.allocation_id.in_([a.id for a in rows])).group_by(PaymentRefundLine.allocation_id))).all())
    gross = sum((a.amount for a in rows),ZERO)
    excess = payment.amount-gross-sum((r.excess_amount for r in refunds),ZERO)
    total_refunded = sum((r.amount for r in refunds),ZERO)
    net = sum((a.amount-returned.get(a.id,ZERO) for a in rows),ZERO)
    if excess<0 or total_refunded>payment.amount or net+excess+total_refunded!=payment.amount or any(returned.get(a.id,ZERO)>a.amount for a in rows):
        raise SettlementError('Нарушен баланс истории оплаты. Изменения остановлены до сверки.')
    return rows,returned,refunds,excess,total_refunded


async def sync_payment_summary(session,payment):
    rows,returned,refunds,excess,total_refunded = await ledger_state(session,payment)
    identities = (await session.execute(select(Obligation.id,Obligation.contract_id).where(Obligation.id.in_([a.obligation_id for a in rows])))).all()
    contracts = sorted({r.contract_id for r in identities})
    totals = {}
    for a in rows:
        totals[a.obligation_id] = totals.get(a.obligation_id,ZERO)+a.amount
    invoice_ids = {a.invoice_id for a in rows if a.invoice_id}
    payment.obligation_id = rows[0].obligation_id if rows else None
    if len(invoice_ids)==1:
        invoice = await session.get(AccountingDocument,next(iter(invoice_ids)))
        payment.invoice_number = invoice.number
    else:
        payment.invoice_number = None
    payment.distribution_json = {**(payment.distribution_json or {}),'contract_id':contracts[0] if len(contracts)==1 else None,
        'contract_ids':contracts,'invoice_id':next(iter(invoice_ids)) if len(invoice_ids)==1 else None,
        'allocations':[{'obligation_id':k,'amount':str(v)} for k,v in sorted(totals.items())],
        'excess':str(excess),'refunded':str(total_refunded),
        'net_allocated':str(sum((a.amount-returned.get(a.id,ZERO) for a in rows),ZERO))}
    if total_refunded==payment.amount:
        payment.status = PaymentRecordStatus.REFUNDED


async def refresh_last_payment_dates(session,contracts):
    for contract in contracts.values():
        latest = await session.scalar(select(func.max(InvoiceAndPayment.payment_date)).select_from(PaymentAllocation)
            .join(InvoiceAndPayment,InvoiceAndPayment.id==PaymentAllocation.payment_id)
            .join(Obligation,Obligation.id==PaymentAllocation.obligation_id)
            .where(Obligation.contract_id==contract.id,allocation_net()>0))
        legacy = await session.scalar(select(func.max(InvoiceAndPayment.payment_date)).join(Obligation,
            InvoiceAndPayment.obligation_id==Obligation.id).where(Obligation.contract_id==contract.id,
            InvoiceAndPayment.ledger_version==0,InvoiceAndPayment.status==PaymentRecordStatus.CONFIRMED))
        contract.last_payment_date = max((v for v in (latest,legacy) if v is not None),default=None)
