"""Deterministic completion checks; no task tracker or signature recognition."""
from decimal import Decimal
from hashlib import sha256
import json

from .closing_documents import closing_periods


def value(obj):
    return getattr(obj,'value',obj)


def completion_check(contract, obligations, documents, submissions):
    periods=closing_periods(contract,obligations)
    issues=[]
    if value(contract.status)!='signed':issues.append('Договор ещё не подписан.')
    if not periods:issues.append('Нет расчётных периодов: проверьте график договора.')
    debt=sum((max(Decimal('0'),r.amount_due-r.amount_paid) for r in obligations),Decimal('0'))
    if debt:issues.append(f'Осталось оплатить по графику: {debt:.2f} ₽.')
    if any(r.amount_due<=0 or r.amount_paid<0 for r in obligations):issues.append('В графике есть некорректные суммы; нужна сверка.')
    evidence=[]
    for period in periods:
        label=f'{period.start:%d.%m.%Y} — {period.end:%d.%m.%Y}'
        matches=[d for d in documents if d.period_start==period.start and value(d.status)!='cancelled']
        if len(matches)!=1:
            issues.append(f'{label}: нужен один акт или УПД за период.');continue
        document=matches[0];snapshot=document.snapshot_json or {}
        if (snapshot.get('period_end')!=period.end.isoformat() or document.amount!=period.amount
            or snapshot.get('contract_version')!=contract.version
            or sorted(snapshot.get('obligation_ids',[]))!=list(period.obligation_ids)):
            issues.append(f'{label}: документ не соответствует текущему графику или версии договора.');continue
        accepted=[s for s in submissions if s.document_id==document.id and s.status=='accepted']
        if value(document.status)!='signed' or len(accepted)!=1:
            issues.append(f'{label}: собственник ещё не подтвердил подписанный экземпляр.');continue
        signed=accepted[0]
        evidence.append({'document_id':document.id,'submission_id':signed.id,'sha256':signed.file_sha256,
            'period_start':period.start.isoformat(),'period_end':period.end.isoformat(),'amount':str(period.amount)})
    current_starts={p.start for p in periods}
    if any(value(d.status)!='cancelled' and d.period_start not in current_starts for d in documents):
        issues.append('Есть документы вне текущего графика; сначала сверьте периоды.')
    snapshot={'contract_id':contract.id,'version':contract.version,'documents':evidence,
        'contract_start':str(contract.start_date),'contract_end':str(contract.end_date),
        'contract_number':getattr(contract,'contract_number',None),
        'contract_total':str(getattr(contract,'total_amount',None)),
        'contract_subject':getattr(contract,'subject',None),
        'obligations':[{'id':r.id,'due':str(r.amount_due),'paid':str(r.amount_paid),'currency':r.currency,
            'start':str(r.period_start),'end':str(r.period_end),'due_date':str(r.due_date)} for r in sorted(obligations,key=lambda r:r.id)]}
    return issues,snapshot


def completion_token(snapshot):
    return sha256(json.dumps(snapshot,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:24]
