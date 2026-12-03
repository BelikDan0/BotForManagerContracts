"""Bind a manual refund decision to an immutable, imported outgoing bank operation."""
from sqlalchemy import or_, select
from src.integrations.payment_settlement import SettlementError
from src.models import StatementImport, StatementOperation, PaymentRefund, InvoiceAndPayment


async def prior_refund(session,*,operation_id,native_id,account,amount,booking_date,payee_inn):
    exact=await session.scalar(select(PaymentRefund).where(PaymentRefund.operation_id.in_(
        [operation_id]+([native_id] if native_id else []))).order_by(PaymentRefund.id).limit(1))
    if exact:return exact,True
    if native_id:return None,False
    # A 1C file need not contain the bank's native ID. Similar manually booked refunds
    # are only candidates for owner review, never automatic links or a second debit.
    query=select(PaymentRefund).join(InvoiceAndPayment,InvoiceAndPayment.id==PaymentRefund.payment_id).where(
        PaymentRefund.amount==amount,PaymentRefund.refund_date==booking_date,
        ~InvoiceAndPayment.bank_operation_id.like('demo:%'),
        or_(InvoiceAndPayment.distribution_json['bank_identity']['account'].as_string()==account,
            InvoiceAndPayment.distribution_json['bank_identity']['account'].as_string().is_(None)))
    if payee_inn:query=query.where(InvoiceAndPayment.payer_inn==payee_inn)
    return await session.scalar(query.order_by(PaymentRefund.id).limit(1)),False


async def refund_evidence(session,key,payment=None):
    op=await session.get(StatementOperation,key,with_for_update=True)
    if op is None or op.direction!='debit' or op.status!='debit_review' or op.refund_id:
        raise SettlementError('Операция выписки уже разобрана или не является списанием на проверке.')
    already,_=await prior_refund(session,operation_id=op.operation_id,native_id=op.native_id,account=op.account,
        amount=op.amount,booking_date=op.booking_date,payee_inn=op.snapshot_json.get('payee_inn'))
    if op.possible_refund_id or already:
        raise SettlementError('В учёте уже найден похожий возврат. Сначала проверьте его привязку из карточки операции выписки; при похожих списаниях нужен их собственный банковский ID.')
    batch=await session.get(StatementImport,op.import_id)
    if batch is None or batch.status!='applied':
        raise SettlementError('Сначала подтвердите импорт выписки.')
    warnings=[]
    if payment is not None:
        if (payment.bank_operation_id or '').startswith('demo:'):
            raise SettlementError('Списание из настоящей выписки нельзя привязать к демонстрационному поступлению.')
        metadata=(payment.distribution_json or {}).get('bank_identity') or {}
        if metadata.get('agency_id') and metadata['agency_id']!=batch.agency_id:
            raise SettlementError('Исходное поступление относится к другому юрлицу исполнителя. Проверьте источник возврата.')
        if metadata.get('account') and metadata['account']!=op.account:
            raise SettlementError('Списание и исходное поступление относятся к разным банковским счетам. Требуется отдельная сверка.')
        if not metadata.get('account'):
            warnings.append('У старого поступления не сохранён банковский счёт. Собственник должен вручную сверить его связь с этим списанием.')
        recipient_inn=op.snapshot_json.get('payee_inn')
        if not recipient_inn or recipient_inn!=payment.payer_inn:
            warnings.append('ИНН получателя возврата не совпал с плательщиком исходного поступления либо отсутствует. Проверьте получателя и укажите основание.')
    return op,{'id':op.id,'operation_id':op.operation_id,'fingerprint':op.fingerprint,'account':op.account,
        'agency_id':batch.agency_id,'amount':str(op.amount),'date':op.booking_date.isoformat(),'native_id':op.native_id},warnings
