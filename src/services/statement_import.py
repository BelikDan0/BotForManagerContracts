"""Owner-confirmed additive bank-file imports. Nothing is sent to an LLM."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo
from sqlalchemy import or_, select, text

from src.integrations.bank_simulation import Receipt, business_today
from src.integrations.payment_settlement import signature
from src.integrations.statement_file import (StatementEntry, StatementFileError, account, parse_statement)
from src.models import (AgencyLegalEntity, InvoiceAndPayment, PaymentRecordStatus, PaymentRefund, StatementImport,
    StatementOperation, UserRole)
from src.services.access import active_user_for_update
from src.services.audit import add_audit
from src.services.workspace import Screen

LABELS={'credit_imported':'Поступление зарегистрировано','debit_review':'Списание: требуется решение собственника',
        'internal':'Перевод между своими счетами','ignored':'Не является возвратом оплаты клиента','refund_linked':'Возврат уже учтён'}


class StatementImportService:
    def __init__(self,sessions,accounting):
        self.sessions,self.accounting=sessions,accounting

    @asynccontextmanager
    async def tx(self,uid,private,action):
        try:
            async with self.sessions.begin() as session:
                await session.execute(text('SELECT pg_advisory_xact_lock(752052, 3)'))
                actor=await active_user_for_update(session,uid)
                if not private or actor is None or actor.role!=UserRole.OWNER:
                    raise PermissionError('Импорт выписки доступен только собственнику в личном чате.')
                yield session,actor
                self.audit(session,actor,action,None,'owner_private_chat')
        except Exception as error:
            await self.failure(uid,action,'validation_or_access' if isinstance(error,(StatementFileError,PermissionError,ValueError)) else 'operation_failed',
                denied=isinstance(error,(StatementFileError,PermissionError,ValueError)))
            raise

    def audit(self,session,actor,action,key,reason,*,entity='statement_imports'):
        add_audit(session,actor=actor,actor_telegram_id=actor.telegram_id,target_entity=entity,target_id=key,
            action=action,reason=reason,result='success')

    async def failure(self,uid,action,reason,*,denied=False):
        async with self.sessions.begin() as session:
            actor=await active_user_for_update(session,uid)
            add_audit(session,actor=actor,actor_telegram_id=uid,target_entity='statement_imports',target_id=None,
                action=action,reason=reason,result='denied' if denied else 'failed')

    async def owned(self,session):
        result={}
        for agency in (await session.scalars(select(AgencyLegalEntity).order_by(AgencyLegalEntity.id))).all():
            value=(agency.bank_details or {}).get('account')
            try:normalized=account(value)
            except StatementFileError:continue
            result[agency.id]=(agency,normalized)
        return result

    async def select_account(self,session,agency_id):
        owned=await self.owned(session)
        if agency_id not in owned:
            raise StatementFileError('У выбранного юрлица нет сохранённого расчётного счёта из 20 цифр. Сначала проверьте карточку исполнителя.')
        agency,number=owned[agency_id]
        if number[5:8]!='810':
            raise StatementFileError('Для импорта выберите рублёвый расчётный счёт.')
        return agency,number,owned

    async def accounts(self,uid,*,private=True):
        async with self.tx(uid,private,'statement_import_accounts') as (session,actor):
            owned=await self.owned(session)
            eligible=[(key,values) for key,values in owned.items() if values[1][5:8]=='810']
            buttons=[(f'{agency.name} · …{number[-4:]}'[:62],f'stmt:upload:{key}') for key,(agency,number) in eligible[:25]]
            text_value=('Импорт настоящей выписки\nВыберите юрлицо и счёт получателя. Принимаются выписка 1С TXT '
                'и таблица CSV/XLSX по описанным колонкам. Сначала будет предварительный просмотр, затем отдельное подтверждение. '
                'Настройки симулятора и доступность API не влияют на загрузку файла.')
            if not owned:text_value+='\nНет сохранённых банковских счетов исполнителя. Загрузите и проверьте его реквизиты при подготовке договора.'
            if not eligible:text_value+='\nНет сохранённых рублёвых счетов. Проверьте реквизиты юрлица исполнителя.'
            if len(eligible)>25:text_value+='\nДругой исполнитель: /bank_import ID_юрлица.'
            buttons.extend([('История импорта','stmt:history:0'),('Поступления и возвраты','settle:list:0:0')])
            return Screen(text_value,tuple(buttons))

    async def upload_context(self,uid,agency_id,*,private=True):
        async with self.tx(uid,private,'statement_upload_start') as (session,actor):
            agency,number,_=await self.select_account(session,agency_id)
            return Screen(f'Пришлите выписку файлом TXT (1С), CSV или XLSX, до 10 МБ и 1000 операций.\n'
                f'Исполнитель: {agency.name}\nСчёт: {number}\n'
                'PDF, фотографии и XLS не принимаются. Для таблиц нужны дата/номер/вид документа, дата проведения, '
                'сумма, валюта, счета обеих сторон, наименования и назначение. '
                'ИНН можно оставить пустым: такое поступление не будет автоматически зачтено.',(('Отмена','stmt:accounts'),))

    async def classify(self,session,entry):
        existing=await session.scalar(select(StatementOperation).where(StatementOperation.operation_id==entry.operation_id).with_for_update())
        alias=await session.scalar(select(StatementOperation).where(StatementOperation.account==entry.account,
            StatementOperation.native_id==entry.native_id)) if entry.native_id else None
        if alias and (existing is None or alias.id!=existing.id):
            raise StatementFileError('Банковский ID уже связан с другим документом. Импорт остановлен до сверки.')
        if existing:
            if existing.fingerprint!=entry.fingerprint or existing.native_id and entry.native_id and existing.native_id!=entry.native_id:
                raise StatementFileError('Ранее импортированный банковский документ изменён. История и оплаты не перезаписываются.')
            return existing,None,None,None
        ids=[entry.operation_id]+([entry.native_id] if entry.native_id else [])
        payment=await session.scalar(select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id.in_(ids)).with_for_update())
        refund=await session.scalar(select(PaymentRefund).where(PaymentRefund.operation_id.in_(ids)))
        if payment:
            metadata=(payment.distribution_json or {}).get('bank_identity') or {}
            if entry.direction!='credit' or metadata.get('statement_fingerprint')!=entry.fingerprint or metadata.get('account')!=entry.account:
                raise StatementFileError('ID операции уже есть в другом банковском источнике без однозначного совпадения реквизитов. Новый зачёт заблокирован до сверки.')
        exact_refund=bool(refund)
        if not refund and entry.direction=='debit' and not entry.internal:
            from src.services.statement_evidence import prior_refund
            refund,exact_refund=await prior_refund(session,operation_id=entry.operation_id,native_id=entry.native_id,
                account=entry.account,amount=Decimal(entry.amount),booking_date=date.fromisoformat(entry.booking_date),payee_inn=entry.payee_inn)
        linked=possible=None
        if refund:
            if entry.direction!='debit' or refund.amount!=Decimal(entry.amount) or refund.refund_date!=date.fromisoformat(entry.booking_date):
                raise StatementFileError('Операция возврата уже учтена с другими реквизитами. Импорт остановлен до сверки.')
            original=await session.get(InvoiceAndPayment,refund.payment_id)
            metadata=(original.distribution_json or {}).get('bank_identity') or {}
            if exact_refund and metadata.get('account')==entry.account and original.currency==entry.currency and original.payer_inn and original.payer_inn==entry.payee_inn:
                linked=refund
            else:possible=refund
        return None,payment,linked,possible

    async def preview(self,uid,agency_id,content,filename,*,private=True):
        async with self.tx(uid,private,'statement_validate_upload') as (session,actor):
            agency,number,owned=await self.select_account(session,agency_id)
            owned_accounts=sorted({n for a,n in owned.values()})
        try:
            parsed=await asyncio.to_thread(parse_statement,content,filename,number,owned_accounts=owned_accounts,today=business_today())
            file_hash=sha256(content).hexdigest()
        except StatementFileError:
            await self.failure(uid,'statement_parse_failed','invalid_file',denied=True)
            raise
        async with self.tx(uid,private,'statement_import_preview') as (session,actor):
            agency,current,owned=await self.select_account(session,agency_id)
            if current!=number or sorted({n for a,n in owned.values()})!=owned_accounts:
                raise StatementFileError('Банковские реквизиты изменились во время обработки. Загрузите выписку заново.')
            old=await session.scalar(select(StatementImport).where(StatementImport.file_sha256==file_hash,StatementImport.account==number))
            if old:
                if old.agency_id!=agency_id:
                    raise StatementFileError('Этот файл уже связан с другим юрлицом на том же счёте. Проверьте реквизиты исполнителя.')
                return old.id
            stats={'new_credit':0,'new_debit':0,'internal':0,'duplicates':0,'existing_refunds':0}
            for entry in parsed.entries:
                self.validate_owner(entry,agency)
                existing,payment,refund,possible=await self.classify(session,entry)
                if existing or payment:stats['duplicates']+=1
                elif entry.internal:stats['internal']+=1
                elif entry.direction=='credit':stats['new_credit']+=1
                elif refund:stats['existing_refunds']+=1
                else:stats['new_debit']+=1
            snapshot={'statement':parsed.serialize(),'agency_inn':agency.inn,'agency_name':agency.name,
                'owned_accounts':owned_accounts,'preview_stats':stats}
            batch=StatementImport(file_sha256=file_hash,format=parsed.format,account=number,agency_id=agency.id,
                period_start=date.fromisoformat(parsed.period_start),period_end=date.fromisoformat(parsed.period_end),
                snapshot_json=snapshot,status='preview',created_by=actor.id)
            session.add(batch);await session.flush()
            self.audit(session,actor,'statement_preview_saved',batch.id,f'format={parsed.format};rows={len(parsed.entries)}')
            return batch.id

    def validate_owner(self,entry,agency):
        own_inn=entry.payee_inn if entry.direction=='credit' else entry.payer_inn
        if own_inn and own_inn!=agency.inn:
            raise StatementFileError('ИНН владельца счёта в выписке не совпадает с выбранным исполнителем. Проверьте счёт и юрлицо.')

    async def batch_record(self,session,key):
        batch=await session.get(StatementImport,key,with_for_update=True)
        if batch is None:raise StatementFileError('Импорт не найден.')
        return batch

    async def confirm(self,uid,key,token,*,private=True):
        async with self.tx(uid,private,'statement_import_confirm') as (session,actor):
            batch=await self.batch_record(session,key)
            if token!=signature(batch.snapshot_json):raise StatementFileError('Подтверждение устарело. Откройте предварительный просмотр заново.')
            if batch.status=='applied':return key
            agency,number,owned=await self.select_account(session,batch.agency_id)
            if number!=batch.account or agency.inn!=batch.snapshot_json['agency_inn'] or sorted({n for a,n in owned.values()})!=batch.snapshot_json['owned_accounts']:
                raise StatementFileError('Реквизиты исполнителя или список своих счетов изменились. Загрузите файл заново.')
            stats={'new_credit':0,'confirmed_credit':0,'review_credit':0,'new_debit':0,'internal':0,'duplicates':0,'existing_refunds':0}
            for raw in batch.snapshot_json['statement']['entries']:
                entry=StatementEntry.restore(raw);self.validate_owner(entry,agency)
                existing,payment,refund,possible=await self.classify(session,entry)
                if existing:
                    if not existing.native_id and entry.native_id:
                        existing.native_id=entry.native_id
                        self.audit(session,actor,'statement_native_id_added',existing.id,'verified_same_document',entity='statement_operations')
                    await self.refresh_refund_candidate(session,existing,actor)
                    stats['duplicates']+=1;continue
                status='internal' if entry.internal else 'credit_imported' if entry.direction=='credit' else 'refund_linked' if refund else 'debit_review'
                record=StatementOperation(import_id=batch.id,operation_id=entry.operation_id,fingerprint=entry.fingerprint,account=entry.account,
                    native_id=entry.native_id,direction=entry.direction,amount=Decimal(entry.amount),booking_date=date.fromisoformat(entry.booking_date),
                    snapshot_json=entry.serialize(),status=status,refund_id=refund.id if refund else None,possible_refund_id=possible.id if possible else None)
                session.add(record);await session.flush()
                if entry.internal:stats['internal']+=1
                elif entry.direction=='credit':
                    if payment:stats['duplicates']+=1
                    else:
                        receipt=Receipt(entry.operation_id,entry.payer_name,entry.payer_inn,Decimal(entry.amount),
                            date.fromisoformat(entry.booking_date),entry.purpose,entry.currency)
                        receipt.validate(allow_unknown_party=True)
                        missing=not entry.payer_inn or not entry.payer_name or not entry.purpose
                        payment=await self.accounting.ingest(session,actor,receipt,source='statement_file',recipient_account=entry.account,
                            recipient_inn=entry.payee_inn,bank_identity={**entry.serialize(),'agency_id':agency.id,'statement_fingerprint':entry.fingerprint},
                            force_review='incomplete_statement_party_or_purpose' if missing else None)
                        stats['new_credit']+=1
                        stats['confirmed_credit' if payment.status==PaymentRecordStatus.CONFIRMED else 'review_credit']+=1
                    record.payment_id=payment.id
                elif refund:stats['existing_refunds']+=1
                else:stats['new_debit']+=1
                self.audit(session,actor,'statement_operation_registered',record.id,f'import={batch.id};status={status}',entity='statement_operations')
            batch.status,batch.approved_by,batch.applied_at='applied',actor.id,datetime.now(timezone.utc)
            batch.result_json=stats
            self.audit(session,actor,'statement_import_applied',batch.id,'owner_confirmed;all_rows_atomic')
            return batch.id

    async def view(self,uid,key,*,private=True,page=0):
        if type(page) is not int or not 0<=page<=10000:raise StatementFileError('Некорректная страница.')
        async with self.tx(uid,private,'statement_import_view') as (session,actor):
            batch=await self.batch_record(session,key);parsed=batch.snapshot_json['statement']
            lines=[f'Импорт ID {batch.id} · {batch.format.upper()}',
                f'{batch.snapshot_json["agency_name"]}\nСчёт: {batch.account}\nПериод: {batch.period_start:%d.%m.%Y} — {batch.period_end:%d.%m.%Y}',
                f'Применён к учёту: {batch.applied_at.astimezone(ZoneInfo("Europe/Moscow")):%d.%m.%Y %H:%M} МСК. Это сохранённый результат; повторное подтверждение его не меняет.' if batch.status=='applied' else 'Предварительный просмотр: оплаты ещё не изменены.']
            stats=batch.result_json if batch.status=='applied' else batch.snapshot_json['preview_stats']
            labels={'new_credit':'Новых поступлений','confirmed_credit':'Автоматически зачтено','review_credit':'Поступлений на решении собственника',
                'new_debit':'Списаний на разборе','internal':'Переводов между своими счетами','duplicates':'Уже учтённых операций','existing_refunds':'Уже учтённых возвратов'}
            lines += [f'{labels[k]}: {v}' for k,v in stats.items()]
            lines += [f'Повторов внутри файла: {parsed["duplicate_rows"]}. Непроведённых документов: {parsed["unexecuted_rows"]}. '
                f'Операций по другим счетам: {parsed["other_account_rows"]}.',
                f'Секций с проверенными остатками и оборотами: {parsed["balances_checked"]}.' if parsed['balances_checked'] else
                'Контрольные остатки и обороты не указаны: проверены реквизиты операций, а не полнота банковской выписки.',
                'Списания сами по себе не уменьшают оплату договора. Возврат привязывает и подтверждает собственник. '
                'Операции не удаляются, если их нет в следующем файле. Повторный импорт не зачисляет деньги дважды.']
            buttons=[]
            if batch.status=='preview':
                buttons.append(('Подтвердить импорт выписки',f'stmt:apply:{batch.id}:{signature(batch.snapshot_json)}'))
                entries=parsed['entries'][page*8:(page+1)*8]
                for e in entries:
                    lines.append(f'{e["booking_date"]} · {"поступление" if e["direction"]=="credit" else "списание"} {e["amount"]} ₽\n'
                        f'Документ № {e["document_number"]} · {e["payer_name"] or "не указан"} → {e["payee_name"] or "не указан"}\n{e["purpose"] or "назначение отсутствует"}')
                count=len(parsed['entries'])
            else:
                keys=[StatementEntry.restore(e).operation_id for e in parsed['entries']]
                operations=list((await session.scalars(select(StatementOperation).where(StatementOperation.operation_id.in_(keys))
                    .order_by(StatementOperation.id).offset(page*8).limit(9))).all())
                for op in operations[:8]:
                    buttons.append((f'Операция ID {op.id} · {op.amount:.2f} ₽ · {LABELS[op.status]}'[:62],f'stmt:op:{op.id}'))
                count=page*8+len(operations)
            if page:buttons.append(('Назад',f'stmt:view:{batch.id}:{page-1}'))
            if count>(page+1)*8:buttons.append(('Далее',f'stmt:view:{batch.id}:{page+1}'))
            buttons.extend([('История импорта','stmt:history:0'),('Поступления и возвраты','settle:list:0:0')])
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def history(self,uid,*,private=True,page=0):
        if type(page) is not int or not 0<=page<=10000:raise StatementFileError('Некорректная страница.')
        async with self.tx(uid,private,'statement_import_history') as (session,actor):
            rows=list((await session.scalars(select(StatementImport).order_by(StatementImport.id.desc()).offset(page*12).limit(13))).all())
            buttons=[(f'ID {b.id} · …{b.account[-4:]} · {b.period_start:%d.%m}—{b.period_end:%d.%m} · '+('импортирован' if b.status=='applied' else 'просмотр'),f'stmt:view:{b.id}:0') for b in rows[:12]]
            if page:buttons.append(('Назад',f'stmt:history:{page-1}'))
            if len(rows)>12:buttons.append(('Далее',f'stmt:history:{page+1}'))
            buttons.append(('Загрузить выписку','stmt:accounts'))
            return Screen('История загрузки банковских файлов. Импорт не изменяет курсор и состояние API/симулятора.',tuple(buttons))

    async def operation(self,session,key):
        op=await session.get(StatementOperation,key,with_for_update=True)
        if op is None:raise StatementFileError('Операция выписки не найдена.')
        return op

    async def refund_start(self,uid,key,*,private=True):
        from src.services.statement_evidence import refund_evidence
        async with self.tx(uid,private,'statement_refund_start') as (session,actor):
            op,_,_=await refund_evidence(session,key)
            return Screen('Введите числовой ID исходного поступления, деньги из которого возвращены. '
                'Он указан в разделе «Поступления и возвраты». После выбора укажите части возврата и отдельно подтвердите решение.',
                (('Отмена',f'stmt:op:{op.id}'),))

    async def refresh_refund_candidate(self,session,op,actor):
        if op.direction!='debit' or op.refund_id or op.status=='internal':return
        from src.services.statement_evidence import prior_refund
        refund,_=await prior_refund(session,operation_id=op.operation_id,native_id=op.native_id,account=op.account,
            amount=op.amount,booking_date=op.booking_date,payee_inn=op.snapshot_json.get('payee_inn'))
        if refund:
            if refund.amount!=op.amount or refund.refund_date!=op.booking_date:
                raise StatementFileError('Выписка и ранее учтённый возврат с тем же ID противоречат друг другу. Нужна сверка.')
            if op.possible_refund_id!=refund.id:
                op.possible_refund_id=refund.id
                self.audit(session,actor,'statement_existing_refund_found',op.id,'metadata_only;no_balance_change',entity='statement_operations')
        elif op.native_id and op.possible_refund_id:
            op.possible_refund_id=None
            self.audit(session,actor,'statement_refund_candidate_disambiguated',op.id,'different_native_bank_id;no_balance_change',entity='statement_operations')

    async def operation_view(self,uid,key,*,private=True):
        async with self.tx(uid,private,'statement_operation_view') as (session,actor):
            op=await self.operation(session,key)
            await self.refresh_refund_candidate(session,op,actor)
            e=op.snapshot_json
            lines=[f'Операция выписки ID {op.id} · {LABELS[op.status]}',f'Счёт: {op.account}\n{op.booking_date:%d.%m.%Y} · {op.amount:.2f} ₽',
                f'Документ № {e["document_number"]} от {e["document_date"]}\nБанковский ID: {op.native_id or "не указан банком"}',
                f'Идентификатор в учёте: {op.operation_id}',f'{e["payer_name"] or "плательщик не указан"} → {e["payee_name"] or "получатель не указан"}',
                e['purpose'] or 'Назначение не указано']
            buttons=[]
            if op.payment_id:buttons.append(('Открыть поступление',f'settle:view:{op.payment_id}'))
            if op.status=='debit_review':
                if op.possible_refund_id:
                    candidate=await session.get(PaymentRefund,op.possible_refund_id)
                    lines.append(f'Есть ранее учтённый возврат ID {candidate.id}: {candidate.amount:.2f} ₽, {candidate.refund_date:%d.%m.%Y}, операция {candidate.operation_id}. '
                        'Это кандидат по ID либо дате, сумме и получателю; связь требует проверки собственником. '
                        'Если это другое похожее списание, загрузите таблицу с его банковским ID для разграничения.')
                    buttons.append(('Исходное поступление кандидата',f'settle:view:{candidate.payment_id}'))
                    buttons.append(('Сверить ранее учтённый возврат',f'stmt:linkask:{op.id}'))
                else:buttons.append(('Это возврат оплаты клиента',f'stmt:refund:{op.id}'))
                buttons.append(('Это другой расход, не возврат',f'stmt:ignoreask:{op.id}'))
            elif op.status=='ignored':buttons.append(('Вернуть на разбор',f'stmt:restore:{op.id}'))
            if op.refund_id:
                refund=await session.get(PaymentRefund,op.refund_id)
                lines.append(f'Учтённый возврат ID {refund.id}. Основание: {refund.reason}')
                buttons.append(('Исходное поступление',f'settle:view:{refund.payment_id}'))
            buttons.append(('К выписке',f'stmt:view:{op.import_id}:0'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def action_preview(self,uid,key,kind,*,private=True):
        async with self.tx(uid,private,'statement_operation_decision_preview') as (session,actor):
            op=await self.operation(session,key)
            if op.status!='debit_review' or kind not in ('ignore','link') or kind=='link' and not op.possible_refund_id:
                raise StatementFileError('Операция уже разобрана или действие недоступно.')
            token=signature({'id':op.id,'fingerprint':op.fingerprint,'kind':kind,'refund_id':op.possible_refund_id})
            label=('Подтверждаю: это не возврат оплаты клиента; график не меняется.' if kind=='ignore' else
                'Подтверждаю по выписке и исходному поступлению: это тот же возврат, который уже учтён. Повторно деньги из оплаты не вычитаются.')
            return Screen(label,(('Подтверждаю решение',f'stmt:{kind}:{op.id}:{token}'),('Отмена',f'stmt:op:{op.id}')))

    async def decide(self,uid,key,kind,token=None,*,private=True):
        async with self.tx(uid,private,'statement_operation_decision') as (session,actor):
            op=await self.operation(session,key)
            expected=signature({'id':op.id,'fingerprint':op.fingerprint,'kind':kind,'refund_id':op.possible_refund_id})
            if kind=='restore' and op.status=='ignored':op.status='debit_review'
            elif kind in ('ignore','link') and token==expected:
                if op.status in ('ignored','refund_linked'):return
                if op.status!='debit_review':raise StatementFileError('Операция уже разобрана.')
                if kind=='link':
                    refund=await session.get(PaymentRefund,op.possible_refund_id)
                    if not refund or refund.amount!=op.amount or refund.refund_date!=op.booking_date:
                        raise StatementFileError('Ранее учтённый возврат не совпадает с выпиской.')
                    taken=await session.scalar(select(StatementOperation.id).where(StatementOperation.refund_id==refund.id,StatementOperation.id!=op.id))
                    if taken:raise StatementFileError('Этот возврат уже связан с другой операцией выписки.')
                    op.refund_id,op.status=refund.id,'refund_linked'
                else:op.status='ignored'
            else:raise StatementFileError('Подтверждение устарело или действие недоступно.')
            self.audit(session,actor,'statement_operation_decided',op.id,f'decision={kind};no_balance_change',entity='statement_operations')
