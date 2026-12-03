"""Owner decisions for explicit invoice splits and already executed bank refunds."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text
from src.integrations.bank_simulation import business_today
from src.integrations.payment_settlement import (SettlementError, ZERO, parse_input, signature,
    validate_allocation, validate_refund)
from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, BankPollState,
    Contract, ContractCompletion, ContractService, ContractStatus, DemoBankOperation, InvoiceAndPayment, Obligation,
    PaymentAllocation, PaymentDecision, PaymentNotification, PaymentRecordStatus, PaymentRefund, PaymentRefundLine,
    Project, User, UserRole, StatementOperation)
from src.services.access import active_user_for_update
from src.services.audit import add_audit
from src.services.payment_ledger import (allocation_balances, ensure_ledger, ledger_state, lock_contracts,
    refresh_last_payment_dates, sync_payment_summary)
from src.services.workspace import Screen


class PaymentSettlementService:
    PAGE_SIZE = 12

    def __init__(self,sessions,accounting):
        self.sessions,self.accounting = sessions,accounting

    @asynccontextmanager
    async def tx(self,uid,private,action):
        try:
            async with self.sessions.begin() as session:
                await session.execute(text('SELECT pg_advisory_xact_lock(752052, 3)'))
                actor = await active_user_for_update(session,uid)
                if not private or actor is None or actor.role!=UserRole.OWNER:
                    raise PermissionError('Распределение поступлений и учёт возвратов доступны только собственнику в личном чате.')
                yield session,actor
                self.audit(session,actor,action,None,'owner_private_chat')
        except Exception as error:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session,uid)
                add_audit(session,actor=actor,actor_telegram_id=uid,target_entity='payment_decisions',target_id=None,
                    action=action,reason='validation_or_access' if isinstance(error,(SettlementError,PermissionError)) else 'operation_failed',
                    result='denied' if isinstance(error,(SettlementError,PermissionError)) else 'failed')
            raise

    def audit(self,session,actor,action,key,reason):
        add_audit(session,actor=actor,actor_telegram_id=actor.telegram_id,target_entity='payment_decisions',
            target_id=key,action=action,reason=reason,result='success')

    async def payment(self,session,key):
        row = await session.get(InvoiceAndPayment,key,with_for_update=True)
        if row is None or not row.bank_operation_id or row.amount<=0 or row.currency!='RUB':
            raise SettlementError('Зарегистрированное банковское поступление не найдено.')
        await ensure_ledger(session,row)
        return row

    async def list(self,uid,contract_id=None,*,private=True,page=0):
        if type(page) is not int or not 0<=page<=10000:
            raise SettlementError('Некорректная страница.')
        async with self.tx(uid,private,'settlement_list') as (session,actor):
            query = select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id.is_not(None),InvoiceAndPayment.currency=='RUB')
            if contract_id:
                contract = await session.get(Contract,contract_id)
                if contract is None:
                    raise SettlementError('Договор не найден.')
                project = await session.get(Project,contract.project_id)
                related = select(PaymentAllocation.payment_id).join(Obligation).where(Obligation.contract_id==contract.id)
                query = query.where(or_(InvoiceAndPayment.id.in_(related),
                    InvoiceAndPayment.distribution_json['contract_id'].as_integer()==contract.id,
                    InvoiceAndPayment.payer_inn==project.inn))
            rows = list((await session.scalars(query.order_by(InvoiceAndPayment.id.desc())
                .offset(page*self.PAGE_SIZE).limit(self.PAGE_SIZE+1))).all())
            buttons = [(f'ID {p.id} · {p.amount:.2f} ₽ · {p.payer_name or "плательщик не указан"}'[:62],f'settle:view:{p.id}') for p in rows[:self.PAGE_SIZE]]
            key = contract_id or 0
            if page:
                buttons.append(('Назад',f'settle:list:{key}:{page-1}'))
            if len(rows)>self.PAGE_SIZE:
                buttons.append(('Далее',f'settle:list:{key}:{page+1}'))
            buttons.append(('К договору',f'desk:contract:{contract_id}') if contract_id else ('Мои клиенты','desk:home'))
            return Screen('Поступления, распределение и возвраты\n\nВыберите зарегистрированное поступление. '
                'Суммы по нескольким счетам задаются явно и применяются только после подтверждения собственника. '
                'Возврат фиксирует выполненную вне бота банковскую операцию.\n'+('Поступлений пока нет.' if not rows else ''),tuple(buttons))

    async def view(self,uid,key,*,private=True):
        async with self.tx(uid,private,'settlement_payment_view') as (session,actor):
            p = await self.payment(session,key)
            allocations,returned,refunds,excess,total_refunded = await ledger_state(session,p)
            lines = [f'Поступление ID {p.id} · {p.bank_operation_id}',f'{p.payer_name or "Не указан"} · ИНН {p.payer_inn or "не указан"}',
                f'Получено: {p.amount:.2f} {p.currency} · {p.payment_date}',
                f'Статус: { {"confirmed":"зачтено","manual_review":"нужно решение собственника","refunded":"полностью возвращено"}[p.status.value]}',
                f'Учтено по этапам сейчас: {sum((a.amount-returned.get(a.id,ZERO) for a in allocations),ZERO):.2f} ₽\n'
                f'Нераспределено сейчас: {excess:.2f} ₽\nВозвращено: {total_refunded:.2f} ₽']
            for a in allocations:
                stage = await session.get(Obligation,a.obligation_id)
                contract = await session.get(Contract,stage.contract_id)
                invoice = await session.get(AccountingDocument,a.invoice_id) if a.invoice_id else None
                label = f'счёт № {invoice.number} (ID {invoice.id})' if invoice else f'этап «{stage.stage_name}» (ID {stage.id})'
                lines.append(f'Зачёт ID {a.id} · {label}\nДоговор № {contract.contract_number} · ID {contract.id}\n'
                    f'Зачтено первоначально: {a.amount:.2f} ₽; возвращено: {returned.get(a.id,ZERO):.2f} ₽; осталось: {a.amount-returned.get(a.id,ZERO):.2f} ₽')
            decisions = (await session.scalars(select(PaymentDecision).where(PaymentDecision.payment_id==p.id,
                PaymentDecision.status=='applied').order_by(PaymentDecision.id))).all()
            for decision in decisions:
                lines.append(f'Решение ID {decision.id} · '+('распределение' if decision.kind=='allocation' else 'возврат')+
                    f'\nОснование: {decision.snapshot_json["input"]["reason"]}')
            for r in refunds:
                lines.append(f'Возврат ID {r.id}: {r.amount:.2f} ₽ · {r.refund_date:%d.%m.%Y}\nОперация: {r.operation_id}\nОснование: {r.reason}')
            from src.services.bank_reconciliation import reconciliation_lines
            agency_id=((p.distribution_json or {}).get('bank_identity') or {}).get('agency_id')
            lines.extend(await reconciliation_lines(session,agency_id))
            buttons = []
            if excess>0 and p.status!=PaymentRecordStatus.REFUNDED and not (p.distribution_json or {}).get('rejected'):
                buttons.append(('Распределить по счетам',f'settle:allocate:{p.id}:0'))
            if total_refunded<p.amount:
                buttons.append(('Учесть выполненный возврат',f'settle:refund:{p.id}'))
            buttons.extend([('Обновить',f'settle:view:{p.id}'),('Все поступления','settle:list:0:0'),('Загрузить выписку','stmt:accounts')])
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def context(self,uid,key,kind,*,private=True,page=0,statement_operation_id=None):
        if kind not in ('allocation','refund') or type(page) is not int or not 0<=page<=10000:
            raise SettlementError('Некорректная операция.')
        async with self.tx(uid,private,'settlement_start') as (session,actor):
            p = await self.payment(session,key)
            rows,returned,refunds,excess,total_refunded = await ledger_state(session,p)
            if kind=='allocation':
                if excess<=0 or p.status==PaymentRecordStatus.REFUNDED or (p.distribution_json or {}).get('rejected'):
                    raise SettlementError('У этого поступления нет доступной суммы для распределения.')
                invoices = (await session.execute(select(AccountingDocument,Obligation,Contract,Project).select_from(AccountingDocument)
                    .join(Obligation,Obligation.id==AccountingDocument.obligation_id).join(Contract,Contract.id==Obligation.contract_id)
                    .join(Project,Project.id==Contract.project_id).where(AccountingDocument.document_type==AccountingDocumentType.INVOICE,
                        AccountingDocument.status==AccountingDocumentStatus.ISSUED,Contract.status==ContractStatus.SIGNED,
                        Contract.currency==p.currency,Obligation.amount_paid<Obligation.amount_due)
                    .order_by(AccountingDocument.id.desc()).offset(page*12).limit(13))).all()
                lines = [f'Распределение поступления ID {p.id}. Доступно: {excess:.2f} ₽.',
                    'Отправьте одной анкетой только выбранные счета. ID берите из списка ниже:\n'
                    'счёт ID = СУММА_ЭТОМУ_СЧЁТУ\nостаток = НЕРАСПРЕДЕЛЁННАЯ_СУММА\nоснование = почему распределяем именно так',
                    'Сумма по счетам плюс остаток должна точно равняться доступной сумме. Для полного распределения укажите остаток = 0. '
                    'Для оплаты за другое юрлицо явно укажите основание в этой анкете.']
                for d,o,c,project in invoices[:12]:
                    lines.append(f'Счёт ID {d.id} · № {d.number} · договор № {c.contract_number}\n{project.legal_entity_name} · ИНН {project.inn}\n'
                        f'Сумма счёта: {d.amount:.2f} ₽; остаток этапа: {max(ZERO,o.amount_due-o.amount_paid):.2f} ₽\n'
                        f'Строка для выбора этого счёта: счёт {d.id} = ВВЕДИТЕ_СУММУ')
                if not invoices:
                    lines.append('Выставленных неоплаченных счетов на этой странице нет. Сначала подготовьте счета из карточек договоров.')
                buttons = []
                if page:
                    buttons.append(('Предыдущие счета',f'settle:allocate:{p.id}:{page-1}'))
                if len(invoices)>12:
                    buttons.append(('Следующие счета',f'settle:allocate:{p.id}:{page+1}'))
            else:
                evidence=None
                if statement_operation_id is not None:
                    from src.services.statement_evidence import refund_evidence
                    _,evidence,_=await refund_evidence(session,statement_operation_id,p)
                if total_refunded>=p.amount:
                    raise SettlementError('Поступление уже полностью возвращено.')
                lines = [f'Возврат по поступлению ID {p.id}. Исходная сумма: {p.amount:.2f} ₽.',
                    'Сначала выполните возврат вне бота и проверьте его в банке. Здесь сохраняется только учёт, '
                    'исходящий перевод не отправляется.\nОтправьте одной анкетой:\n'
                    'операция = УНИКАЛЬНЫЙ_ID_ВОЗВРАТА_В_БАНКЕ\nдата = ДД.ММ.ГГГГ\n'
                    'зачёт ID = СУММА_ВОЗВРАТА_ПО_ЭТОМУ_ЗАЧЁТУ\nпереплата = СУММА_ВОЗВРАТА_НЕРАСПРЕДЕЛЁННЫХ_ДЕНЕГ\n'
                    'основание = причина возврата и подтверждение банковской операции',
                    f'Нераспределённых денег для возврата: {excess:.2f} ₽. Для возврата только по зачётам строку «переплата» можно не указывать.']
                if evidence:
                    lines[1] = ('Списание из выписки: '+evidence['amount']+' ₽, дата '+evidence['date']+
                        '. Операция ID '+str(evidence['id'])+'. Банковский ID: '+str(evidence['native_id'] or 'не указан')+
                        '. Дата и ID операции уже зафиксированы выпиской.\n'
                        'Введите только выбранные части возврата и основание:\nзачёт ID = СУММА\nпереплата = СУММА\nоснование = ПРИЧИНА ВОЗВРАТА\n'
                        'Итог должен точно равняться сумме списания из выписки. Не вводите строки «операция» и «дата» повторно.')
                for a in rows:
                    stage = await session.get(Obligation,a.obligation_id)
                    invoice = await session.get(AccountingDocument,a.invoice_id) if a.invoice_id else None
                    lines.append(f'Зачёт ID {a.id} · '+(f'счёт № {invoice.number} (ID {invoice.id})' if invoice else f'этап ID {stage.id}')+
                        f' · доступно вернуть: {a.amount-returned.get(a.id,ZERO):.2f} ₽\n'
                        f'Строка для выбора этого зачёта: зачёт {a.id} = ВВЕДИТЕ_СУММУ')
                lines.append('Возврат зачтённых средств уменьшает оплату этапов и может снова создать долг. '
                    'Возврат переплаты не меняет оплату договора. Рабочий статус и архив автоматически не меняются.')
                buttons = []
            buttons.append(('Отмена',f'settle:view:{p.id}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def build_snapshot(self,session,p,kind,data):
        rows,returned,refunds,excess,total_refunded = await ledger_state(session,p)
        stage_ids = [a.obligation_id for a in rows]
        selected_invoices = []
        if kind=='allocation':
            if p.status==PaymentRecordStatus.REFUNDED or (p.distribution_json or {}).get('rejected'):
                raise SettlementError('Это поступление недоступно для зачёта.')
            selected_invoices = list((await session.scalars(select(AccountingDocument).where(
                AccountingDocument.id.in_([int(k) for k in data['lines']])))).all())
            stage_ids += [d.obligation_id for d in selected_invoices if d.obligation_id]
        contract_ids = list((await session.scalars(select(Obligation.contract_id).where(Obligation.id.in_(stage_ids)).distinct())).all())
        projects,contracts,stages = await lock_contracts(session,contract_ids)
        targets = {};selected = {};warnings=[]
        if kind=='allocation':
            for raw in selected_invoices:
                d = await session.get(AccountingDocument,raw.id,with_for_update=True,populate_existing=True)
                stage = stages.get(d.obligation_id)
                contract = contracts.get(stage.contract_id) if stage else None
                if (not stage or not contract or d.contract_id!=contract.id or contract.status!=ContractStatus.SIGNED
                    or d.document_type!=AccountingDocumentType.INVOICE or d.status!=AccountingDocumentStatus.ISSUED
                    or stage.currency!=p.currency or contract.currency!=p.currency):
                    continue
                project = projects[contract.project_id]
                source=(p.distribution_json or {}).get('bank_identity') or {}
                if source.get('agency_id') and contract.executor_legal_entity_id!=source['agency_id']:
                    raise SettlementError('Исполнитель выбранного счёта отличается от юрлица, получившего деньги по выписке. Проверьте договор.')
                ledger = allocation_balances()
                used = await session.scalar(select(func.coalesce(func.sum(ledger.c.net),0)).where(ledger.c.invoice_id==d.id))
                targets[str(d.id)] = max(ZERO,min(stage.amount_due-stage.amount_paid,d.amount-used))
                selected[str(d.id)] = {'invoice_id':d.id,'number':d.number,'obligation_id':stage.id,'contract_id':contract.id,
                    'contract_number':contract.contract_number,'project_id':project.id,'company':project.legal_entity_name,
                    'inn':project.inn,'currency':contract.currency,'amount':str(d.amount),'available':str(targets[str(d.id)]),
                    'amount_due':str(stage.amount_due),'amount_paid':str(stage.amount_paid)}
                if p.payer_inn!=project.inn:
                    warnings.append(f'Счёт ID {d.id}: плательщик — другое юрлицо. Основание ручного зачёта: {data["reason"]}')
            total = validate_allocation(data,excess,targets)
            # A malformed import must not allow two invoices to consume the same stage twice.
            by_stage = {}
            for key,value in data['lines'].items():
                oid = selected[key]['obligation_id']; by_stage[oid] = by_stage.get(oid,ZERO)+Decimal(value)
            if any(value>stages[key].amount_due-stages[key].amount_paid for key,value in by_stage.items()):
                raise SettlementError('Выбранные счета вместе превышают остаток одного этапа.')
        else:
            total = validate_refund(data,excess,{str(a.id):a.amount-returned.get(a.id,ZERO) for a in rows},
                p.payment_date,p.amount,total_refunded)
            evidence=None
            if data.get('statement_operation_id') is not None:
                from src.services.statement_evidence import refund_evidence
                _,evidence,evidence_warnings=await refund_evidence(session,data['statement_operation_id'],p)
                if (total!=Decimal(evidence['amount']) or data['operation_id']!=evidence['operation_id'] or data['date']!=evidence['date']):
                    raise SettlementError('Сумма, дата и идентификатор возврата должны точно совпадать с выбранным списанием выписки.')
                warnings.extend(evidence_warnings)
            else:
                imported=await session.scalar(select(StatementOperation.id).where(or_(
                    StatementOperation.operation_id==data['operation_id'],StatementOperation.native_id==data['operation_id'])).limit(1))
                if imported:
                    raise SettlementError('Операция уже есть в загруженной выписке. Откройте её карточку и выберите «Это возврат оплаты клиента», чтобы не учесть списание дважды.')
            duplicate = await session.scalar(select(PaymentRefund.id).where(PaymentRefund.operation_id==data['operation_id']))
            credit = await session.scalar(select(InvoiceAndPayment.id).where(InvoiceAndPayment.bank_operation_id==data['operation_id']))
            posted = await session.scalar(select(DemoBankOperation.id).where(DemoBankOperation.operation_id==data['operation_id']))
            if duplicate or credit or posted:
                raise SettlementError('Этот ID банковской операции уже зарегистрирован. Повтор возврата не выполняется.')
            for a in rows:
                if str(a.id) not in data['lines']:
                    continue
                stage = stages[a.obligation_id]; contract = contracts[stage.contract_id]; project = projects[contract.project_id]
                if stage.currency!=p.currency or stage.amount_paid<Decimal(data['lines'][str(a.id)]):
                    raise SettlementError('Учтённая оплата этапа меньше возврата или валюта отличается. Нужна сверка.')
                selected[str(a.id)] = {'allocation_id':a.id,'invoice_id':a.invoice_id,'obligation_id':stage.id,
                    'contract_id':contract.id,'contract_number':contract.contract_number,'project_id':project.id,
                    'company':project.legal_entity_name,'inn':project.inn,'available':str(a.amount-returned.get(a.id,ZERO)),
                    'amount_paid':str(stage.amount_paid),'amount_due':str(stage.amount_due)}
                if await session.get(ContractCompletion,contract.id):
                    warnings.append(f'Договор ID {contract.id} уже завершён. Возврат будет учтён; историческое завершение и архив сохранятся. Долг потребует отдельного разбора собственником.')
            # Several old allocations can refer to the same obligation.
            by_stage = {}
            for key,value in data['lines'].items():
                oid = selected[key]['obligation_id']; by_stage[oid] = by_stage.get(oid,ZERO)+Decimal(value)
            if any(value>stages[key].amount_paid for key,value in by_stage.items()):
                raise SettlementError('Общий возврат по этапу превышает его учтённую оплату.')
        snapshot = {'schema':1,'payment_id':p.id,'kind':kind,'input':data,'selected':selected,'warnings':warnings,
            'total':str(total),'source':{'amount':str(p.amount),'currency':p.currency,'payer_inn':p.payer_inn,
            'operation_id':p.bank_operation_id,'status':p.status.value,'payment_date':str(p.payment_date),
            'excess':str(excess),'refunded':str(total_refunded),
            'allocations':[{'id':a.id,'obligation_id':a.obligation_id,'invoice_id':a.invoice_id,'amount':str(a.amount),
                'returned':str(returned.get(a.id,ZERO))} for a in rows]}}
        if kind=='refund' and data.get('statement_operation_id') is not None:
            snapshot['statement_evidence']=evidence
        return snapshot,projects,contracts,stages

    def preview_screen(self,case):
        s = case.snapshot_json; data=s['input']; refund=case.kind=='refund'
        lines = [f'Проверьте {"учёт возврата" if refund else "распределение"} · поступление ID {case.payment_id}',
                 f'Исходная сумма: {s["source"]["amount"]} {s["source"]["currency"]}']
        for key,value in data['lines'].items():
            target = s['selected'][key]
            label = f'Зачёт ID {key}' if refund else f'Счёт № {target["number"]} · ID {key}'
            lines.append(f'{label}: {value} ₽\nДоговор № {target["contract_number"]} · {target["company"]}')
        lines += [f'{"Возврат нераспределённых денег" if refund else "Остаток без распределения"}: {data["excess"]} ₽',
                  f'Итого {"вернётся из учёта" if refund else "зачтётся по счетам"}: {s["total"]} ₽',f'Основание: {data["reason"]}']
        if refund:
            lines += [f'Банковская операция: {data["operation_id"]} · дата {data["date"]}',
                'Подтвердите: возврат уже выполнен вне бота, идентификатор, сумма и получатель сверены в банке. Кнопка изменяет только учёт.']
        else:
            lines.append('Подтвердите выбранные счета, суммы и остаток. Ранее зачтённые части этого поступления сохраняются.')
        lines += s['warnings']
        return Screen('\n\n'.join(lines),(('Подтверждаю решение собственника',f'settle:confirm:{case.id}:{signature(s)}'),
            ('Изменить анкету',f'settle:{"refund" if refund else "allocate"}:{case.payment_id}'+('' if refund else ':0')),
            ('К поступлению',f'settle:view:{case.payment_id}')))

    async def preview(self,uid,key,kind,input_text,request_key,*,private=True,statement_operation_id=None):
        async with self.tx(uid,private,'settlement_preview') as (session,actor):
            p = await self.payment(session,key)
            if not isinstance(request_key,str) or len(request_key)!=32 or any(c not in '0123456789abcdef' for c in request_key):
                raise SettlementError('Откройте операцию из карточки поступления заново.')
            if statement_operation_id is not None:
                from src.services.statement_evidence import refund_evidence
                if kind!='refund':raise SettlementError('Выписка привязывается только к возврату.')
                _,evidence,_=await refund_evidence(session,statement_operation_id,p)
                import re
                if re.search(r'(?im)^\s*(операция|дата)\s*=',input_text):
                    raise SettlementError('Дата и ID уже взяты из выписки. Отправьте только части по зачётам, переплату и основание.')
                from datetime import date as calendar_date
                actual_day=calendar_date.fromisoformat(evidence['date']).strftime('%d.%m.%Y')
                input_text=f'операция = {evidence["operation_id"]}\nдата = {actual_day}\n'+input_text
            data = parse_input(input_text,kind,today=business_today())
            if statement_operation_id is not None:data['statement_operation_id']=statement_operation_id
            old = await session.scalar(select(PaymentDecision).where(PaymentDecision.request_key==request_key))
            if old:
                if old.payment_id!=key or old.kind!=kind or old.snapshot_json['input']!=data:
                    raise SettlementError('Анкета изменена. Откройте новое подтверждение из карточки поступления.')
                return self.preview_screen(old)
            snapshot,_,_,_ = await self.build_snapshot(session,p,kind,data)
            case = PaymentDecision(payment_id=p.id,request_key=request_key,kind=kind,status='preview',
                snapshot_json=snapshot,created_by=actor.id)
            session.add(case); await session.flush()
            self.audit(session,actor,'settlement_preview_saved',case.id,f'payment={p.id};kind={kind}')
            return self.preview_screen(case)

    async def notify(self,session,case,p,projects,contracts,totals):
        pending = list((await session.scalars(select(PaymentNotification).where(PaymentNotification.payment_id==p.id,
            PaymentNotification.status=='pending',or_(PaymentNotification.kind.in_(('confirmed','review')),PaymentNotification.kind.like('settlement:%'))).with_for_update())).all())
        pending_projects = {job.project_id for job in pending if job.project_id}
        for job in pending:
            job.status='cancelled'
        allocations,returned,_,_,_ = await ledger_state(session,p)
        allocation_stages = dict((await session.execute(select(Obligation.id,Obligation.contract_id).where(
            Obligation.id.in_([a.obligation_id for a in allocations])))).all())
        current_net = {}; current_returned = {}
        for allocation in allocations:
            contract = contracts.get(allocation_stages[allocation.obligation_id])
            if contract:
                pid = contract.project_id
                current_net[pid] = current_net.get(pid,ZERO)+allocation.amount-returned.get(allocation.id,ZERO)
                current_returned[pid] = current_returned.get(pid,ZERO)+returned.get(allocation.id,ZERO)
        # If an earlier notice was not delivered yet, replace it with a scoped current summary,
        # including projects whose parts were unaffected by this particular decision.
        notices = {pid:ZERO for pid in pending_projects if pid in projects}
        notices.update(totals or {None:Decimal(case.snapshot_json['total'])})
        users = list((await session.scalars(select(User).where(User.is_active.is_(True),User.role!=UserRole.DISABLED))).all())
        for project_id,value in notices.items():
            project = projects.get(project_id)
            contract_ids = [c.id for c in contracts.values() if c.project_id==project_id]
            specialists = set((await session.scalars(select(ContractService.responsible_user_id).where(ContractService.contract_id.in_(contract_ids)))).all()) if project else set()
            for user in users:
                allowed = user.role==UserRole.OWNER or project and (
                    user.role==UserRole.SALES and user.id==project.assigned_sales_id or user.role==UserRole.PM and user.id in specialists)
                if not allowed:
                    continue
                title = ('Учёт поступления обновлён' if value==0 else
                    'Возврат учтён по решению собственника' if case.kind=='refund' else 'Оплата распределена по решению собственника')
                body = f'{title}\nПоступление ID {p.id}\n'
                if project:
                    body += f'{project.legal_entity_name} · проект ID {project.id}\nСумма текущего изменения по этому проекту: {value:.2f} ₽.\n'
                    body += f'По этому поступлению в оплате проекта сейчас: {current_net.get(project_id,ZERO):.2f} ₽; возвращено: {current_returned.get(project_id,ZERO):.2f} ₽.\n'
                    body += f'Платёжный статус: {project.payment_status.value}. Рабочий статус: {project.work_status.value}.\n'
                    body += 'Подробности по договору доступны в «Мои клиенты».'
                else:
                    body += f'Возвращено нераспределённых денег: {value:.2f} ₽. Доступный остаток: {(p.distribution_json or {}).get("excess","0.00")} ₽.'
                session.add(PaymentNotification(payment_id=p.id,user_id=user.id,project_id=project_id,
                    kind=f'settlement:{case.id}:{project_id or 0}',body=body,status='pending',attempts=0))

    async def confirm(self,uid,key,token,*,private=True):
        async with self.tx(uid,private,'settlement_confirm') as (session,actor):
            identity = await session.scalar(select(PaymentDecision.payment_id).where(PaymentDecision.id==key))
            if identity is None:
                raise SettlementError('Решение не найдено.')
            p = await self.payment(session,identity)
            case = await session.get(PaymentDecision,key,with_for_update=True)
            if token!=signature(case.snapshot_json):
                raise SettlementError('Подтверждение устарело. Откройте анкету заново.')
            if case.status=='applied':
                return p.id
            current,projects,contracts,stages = await self.build_snapshot(session,p,case.kind,case.snapshot_json['input'])
            if signature(current)!=signature(case.snapshot_json):
                raise SettlementError('Оплата, распределение, возвраты или остатки счетов изменились после просмотра. Подготовьте новое подтверждение.')
            data=case.snapshot_json['input']; totals={}
            if case.kind=='allocation':
                for invoice_id,value in data['lines'].items():
                    target = current['selected'][invoice_id]; stage=stages[target['obligation_id']]; part=Decimal(value)
                    session.add(PaymentAllocation(payment_id=p.id,obligation_id=stage.id,invoice_id=int(invoice_id),decision_id=case.id,amount=part))
                    stage.amount_paid += part
                    totals[target['project_id']] = totals.get(target['project_id'],ZERO)+part
                    self.audit(session,actor,'payment_invoice_allocated',case.id,f'payment={p.id};invoice={invoice_id};amount={part}')
                p.status=PaymentRecordStatus.CONFIRMED
                p.distribution_json={**(p.distribution_json or {}),'reason':'owner_explicit_invoice_allocation',
                    'confirmed_by':actor.id,'confirmation_method':'explicit_invoice_split'}
            else:
                refund=PaymentRefund(payment_id=p.id,decision_id=case.id,operation_id=data['operation_id'],
                    refund_date=date.fromisoformat(data['date']),amount=Decimal(current['total']),excess_amount=Decimal(data['excess']),
                    reason=data['reason'],approved_by=actor.id)
                session.add(refund); await session.flush()
                if data.get('statement_operation_id') is not None:
                    imported=await session.get(StatementOperation,data['statement_operation_id'],with_for_update=True)
                    imported.refund_id,imported.status=refund.id,'refund_linked'
                affected=set()
                for allocation_id,value in data['lines'].items():
                    target=current['selected'][allocation_id]; stage=stages[target['obligation_id']]; part=Decimal(value)
                    session.add(PaymentRefundLine(refund_id=refund.id,allocation_id=int(allocation_id),amount=part))
                    stage.amount_paid -= part
                    affected.add(stage.id)
                    totals[target['project_id']] = totals.get(target['project_id'],ZERO)+part
                for oid in affected:
                    stages[oid].reminder_cycle += 1
                self.audit(session,actor,'payment_refund_recorded',case.id,f'payment={p.id};refund={refund.id};bank_operation_attested_by_owner')
            await session.flush()
            await sync_payment_summary(session,p)
            for project in projects.values():
                await self.accounting.refresh(session,project)
            await refresh_last_payment_dates(session,contracts)
            case.status,case.approved_by,case.approved_at='applied',actor.id,datetime.now(timezone.utc)
            if case.kind=='refund' and Decimal(data['excess'])>0:
                totals[None]=Decimal(data['excess'])
            await self.notify(session,case,p,projects,contracts,totals)
            self.audit(session,actor,'settlement_applied',case.id,f'payment={p.id};kind={case.kind};owner_confirmed')
            return p.id
