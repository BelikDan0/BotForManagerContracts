"""Owner controls for a bank ledger and separate receipt accounting."""
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4
from src.integrations.bank_simulation import business_today

from sqlalchemy import func, select, text

from src.integrations.bank_simulation import Receipt, ZERO, allocate, balances, mentions_contract
from src.integrations.invoices import select_invoice_reference
from src.models import (AgencyLegalEntity, AccountingDocument, AccountingDocumentType, BankPollState, DemoBankAccount, DemoBankOperation, Contract, ContractStatus, ContractService, InvoiceAndPayment, Obligation,
                        ObligationStatus, PaymentNotification, PaymentRecordStatus, PaymentStatus,
                        Project, User, UserRole, PaymentAllocation, PaymentRefund)
from src.services.access import active_user_for_update
from src.services.audit import add_audit
from src.services.workspace import Screen

SCENARIOS = {'full': 'Полная оплата остатка', 'partial': 'Частичная оплата (50%)',
             'over': 'Переплата (+100 ₽)', 'unknown': 'Неизвестный плательщик'}


class BankSimulationService:
    def __init__(self, sessions, *, enabled=False):
        self.sessions, self.enabled = sessions, enabled
        self.poller = None

    @asynccontextmanager
    async def transaction(self, telegram_id, private, action):
        try:
            denied = False
            async with self.sessions.begin() as session:
                # A single, transaction-scoped lock makes operation replay and different
                # owners/processes safe. Unique bank_operation_id remains the DB guard.
                await session.execute(text('SELECT pg_advisory_xact_lock(752052, 3)'))
                actor = await active_user_for_update(session, telegram_id)
                if not (self.enabled and private and actor and actor.role == UserRole.OWNER):
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity='bank_simulation', target_id=None, action=action,
                              reason='enabled_owner_private_required', result='denied')
                    denied = True
                else:
                    self.audit(session, actor, action, None, 'success')
                    yield session, actor
            if denied:
                raise PermissionError('Симулятор доступен собственнику в личном чате при BANK_SIMULATION_ENABLED=true.')
        except PermissionError:
            raise
        except Exception:
            async with self.sessions.begin() as audit_session:
                add_audit(audit_session, actor=None, actor_telegram_id=telegram_id,
                          target_entity='bank_simulation', target_id=None, action=action,
                          reason='operation_rolled_back', result='failed')
            raise

    def audit(self, session, actor, action, target_id, result, reason='bank_accounting'):
        add_audit(session, actor=actor, actor_telegram_id=actor.telegram_id if actor else None,
                  target_entity='invoices_and_payments', target_id=target_id,
                  action=action, reason=reason, result=result)

    async def contract(self, session, contract_id):
        # Lock project before contract to agree with other workspace mutations.
        project = await session.scalar(select(Project).join(Contract).where(Contract.id == contract_id).with_for_update(of=Project))
        contract = await session.get(Contract, contract_id, with_for_update=True)
        if not project or not contract or contract.status != ContractStatus.SIGNED:
            raise ValueError('Выберите подписанный договор. Сначала зарегистрируйте подписанный экземпляр.')
        obligations = list((await session.scalars(select(Obligation).where(
            Obligation.contract_id == contract.id).order_by(Obligation.id).with_for_update())).all())
        if not obligations or any(o.currency != contract.currency for o in obligations) or contract.currency != 'RUB':
            raise ValueError('Нужен сохранённый график оплат в RUB. Проверьте /contract_finance.')
        return contract, project, obligations

    async def refresh(self, session, project):
        rows = list((await session.scalars(select(Obligation).join(Contract).where(
            Contract.project_id == project.id, Contract.status == ContractStatus.SIGNED).with_for_update(of=Obligation))).all())
        for o in rows:
            o.status = (ObligationStatus.PAID if o.amount_paid >= o.amount_due else
                        ObligationStatus.OVERDUE if o.due_date and o.due_date < business_today() else
                        ObligationStatus.PARTIAL if o.amount_paid > ZERO else ObligationStatus.PENDING)
        _, remaining, debt = balances(rows, business_today())
        project.payment_status = PaymentStatus.DEBT if debt else PaymentStatus.WAITING if remaining else PaymentStatus.OK

    async def menu(self, telegram_id, contract_id=None, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_menu') as (session, actor):
            if contract_id is None:
                contracts = (await session.scalars(select(Contract).where(Contract.status == ContractStatus.SIGNED)
                            .order_by(Contract.id.desc()).limit(15))).all()
                return Screen('Тестовый банк · поступления сначала попадают на счёт, затем в учёт при чтении выписки.\n'
                              'Используйте копию БД и тестовую таблицу. Выберите подписанный договор.\n'
                              'Другой договор: /bank ID. Спорные поступления: /bank_review.\n'
                              'Свои реквизиты: /bank_receipt (справка).',
                              tuple([('Счёт, выписка и состояние опроса', 'bank:account')] + [(f'№ {c.contract_number} · ID {c.id}', f'bank:menu:{c.id}') for c in contracts]))
            contract, project, obligations = await self.contract(session, contract_id)
            paid, outstanding, debt = balances(obligations, business_today())
            payments = (await session.scalars(select(InvoiceAndPayment).where(
                InvoiceAndPayment.distribution_json['contract_id'].as_integer() == contract_id,
                InvoiceAndPayment.bank_operation_id.like('demo:%')).order_by(InvoiceAndPayment.id.desc()))).all()
            excess = sum((Decimal((p.distribution_json or {}).get('excess', '0')) for p in payments
                          if p.status == PaymentRecordStatus.CONFIRMED), ZERO)
            token = uuid4().hex
            buttons = [(label, f'bank:sim:{contract_id}:{scenario}:{token}') for scenario, label in SCENARIOS.items()]
            buttons += [('Нет оплаты / проверить задолженность', f'bank:check:{contract_id}'),
                        ('Обновить / новые тестовые поступления', f'bank:menu:{contract_id}'),
                        ('Спорные платежи', 'bank:reviews'),
                        ('Счёт и выписка банка', 'bank:account'),
                        ('Прочитать выписку сейчас', 'bank:sync'),
                        ('Повторно прочитать выписку с начала', 'bank:replay')]
            if payments:
                buttons.append(('Повтор последнего поступления', f'bank:repeat:{payments[0].id}'))
            return Screen(f'ДЕМО банка · договор № {contract.contract_number} · ID {contract.id}\n'
                          f'Плательщик: {project.legal_entity_name}, ИНН {project.inn}\n'
                          f'Учтено в графике: {paid:.2f} ₽\nОсталось по графику: {outstanding:.2f} ₽\n'
                          f'Просроченная задолженность на {business_today()}: {debt:.2f} ₽\n'
                          f'Нераспределённая переплата демо: {excess:.2f} ₽\n'
                          'Кнопки создают перевод на банковском счёте. Бот учтёт его при следующем опросе выписки.\n'
                          'До опроса остаток договора не меняется. Несколько НОВЫХ кнопок до опроса означают несколько переводов.\n'
                          'Для нового поступления обновите меню. Sheets обновляется фоновой выгрузкой: /registry_status.', tuple(buttons))

    async def simulate(self, telegram_id, contract_id, scenario, token, *, private=True):
        if scenario not in SCENARIOS or len(token) != 32 or any(c not in '0123456789abcdef' for c in token):
            raise ValueError('Некорректная кнопка. Откройте /bank.')
        operation_id = f'demo:{contract_id}:{scenario}:{token}'
        async with self.transaction(telegram_id, private, 'bank_demo_receipt') as (session, actor):
            posted = await session.scalar(select(DemoBankOperation).where(DemoBankOperation.operation_id == operation_id))
            if posted:
                self.audit(session, actor, 'demo_bank_post_duplicate', None, 'duplicate')
                return self.posted_result(posted, duplicate=True)
            existing = await session.scalar(select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id == operation_id))
            if existing:
                self.audit(session, actor, 'bank_duplicate_ignored', existing.id, 'duplicate')
                return self.result(existing, duplicate=True)
            contract, project, obligations = await self.contract(session, contract_id)
            _, remaining, _ = balances(obligations, business_today())
            if scenario in {'full', 'partial'} and remaining <= ZERO:
                raise ValueError('График уже оплачен. Для проверки используйте другой тестовый договор или кнопку переплаты.')
            amount = max(Decimal('.01'), (remaining / 2).quantize(Decimal('.01'))) if scenario == 'partial' else remaining
            if scenario == 'over':
                amount += Decimal('100.00')
            if scenario == 'unknown':
                amount = Decimal('100.00')
            unknown_inn = '0000000000'
            if scenario == 'unknown':
                for candidate in range(10000):
                    unknown_inn = f'{candidate:010d}'
                    if not await session.scalar(select(Project.id).where(Project.inn == unknown_inn)):
                        break
                else:
                    raise ValueError('Не удалось подобрать свободный тестовый ИНН.')
            receipt = Receipt(operation_id, 'Тестовый неизвестный плательщик' if scenario == 'unknown' else project.legal_entity_name,
                              unknown_inn if scenario == 'unknown' else project.inn, amount, business_today(),
                              f'Оплата по договору № {contract.contract_number}')
            receipt.validate()
            return await self.post(session, actor, receipt)

    async def receive(self, telegram_id, receipt, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_custom_receipt') as (session, actor):
            receipt.validate()
            if not receipt.operation_id.startswith('demo:custom:'):
                raise ValueError('Используйте префикс demo:custom: для тестовых операций.')
            return await self.post(session, actor, receipt)

    def posted_result(self, operation, duplicate=False):
        return (('Повтор: нового перевода не создано.\n' if duplicate else '') +
                f'ТЕСТОВЫЙ БАНК · перевод {operation.operation_id}\n'
                f'{operation.payer_name}, ИНН {operation.payer_inn}\n'
                f'{operation.amount:.2f} {operation.currency} · {operation.payment_date}\n'
                f'Назначение: {operation.purpose}\n'
                'Деньги поступили на банковский счёт. Учёт договора обновится отдельно, после чтения выписки.\n'
                'Проверить: /bank_account. Прочитать сейчас: /bank_sync.')

    async def post(self, session, actor, receipt):
        """Only bank-side posting; deliberately no obligations/notifications here."""
        if await session.scalar(select(PaymentRefund.id).where(PaymentRefund.operation_id==receipt.operation_id)):
            raise ValueError('ID операции уже зарегистрирован как возврат. Для нового поступления нужен его собственный банковский ID.')
        account = await session.get(DemoBankAccount, 1)
        if account is None:
            raise ValueError('Примените миграции: python -m alembic upgrade head')
        existing = await session.scalar(select(DemoBankOperation).where(DemoBankOperation.operation_id == receipt.operation_id))
        if existing:
            if (existing.amount != receipt.amount or existing.payer_inn != receipt.payer_inn or
                existing.payer_name != receipt.payer_name or existing.currency != receipt.currency or
                existing.payment_date != receipt.payment_date or existing.purpose != receipt.purpose):
                raise ValueError('ID банковской операции уже существует с другими реквизитами.')
            self.audit(session, actor, 'demo_bank_post_duplicate', None, 'duplicate')
            return self.posted_result(existing, duplicate=True)
        # Preserve idempotency of operations created by the previous demo version.
        legacy = await session.scalar(select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id == receipt.operation_id))
        if legacy:
            payment = await self.ingest(session, actor, receipt)
            return self.result(payment, duplicate=True)
        operation = DemoBankOperation(account_id=account.id, operation_id=receipt.operation_id,
            payer_name=receipt.payer_name, payer_inn=receipt.payer_inn, amount=receipt.amount,
            currency=receipt.currency, payment_date=receipt.payment_date, purpose=receipt.purpose)
        session.add(operation)
        await session.flush()
        add_audit(session, actor=actor, actor_telegram_id=actor.telegram_id,
                  target_entity='demo_bank_operations', target_id=operation.id,
                  action='demo_bank_credit_posted', reason='test_bank_ledger', result='success')
        return self.posted_result(operation)

    async def ingest(self, session, actor, receipt, context_contract_id=None, *, source="bank_simulation", recipient_account=None, recipient_inn=None, bank_identity=None, force_review=None):
        if await session.scalar(select(PaymentRefund.id).where(PaymentRefund.operation_id==receipt.operation_id)):
            raise ValueError('ID операции уже зарегистрирован как возврат. Нужна сверка банковских данных.')
        existing = await session.scalar(select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id == receipt.operation_id))
        if existing:
            if (existing.amount != receipt.amount or existing.payer_inn != receipt.payer_inn or
                existing.payer_name != receipt.payer_name or existing.currency != receipt.currency or
                existing.payment_date != receipt.payment_date or (existing.distribution_json or {}).get('purpose') != receipt.purpose):
                raise ValueError('ID операции уже существует с другими реквизитами. Учёт не изменён.')
            self.audit(session, actor, 'bank_duplicate_ignored', existing.id, 'duplicate')
            return existing
        scope = [Contract.executor_legal_entity.has(AgencyLegalEntity.bank_details["account"].as_string()==recipient_account)] if recipient_account else []
        if bank_identity and bank_identity.get('agency_id'):
            scope.append(Contract.executor_legal_entity_id==bank_identity['agency_id'])
        if recipient_inn:
            scope.append(Contract.executor_legal_entity.has(AgencyLegalEntity.inn==recipient_inn))
        rows = (await session.execute(select(Contract, Project).join(Project).where(*scope,
            Project.inn == receipt.payer_inn, Contract.status == ContractStatus.SIGNED,
            Contract.currency == receipt.currency))).all()
        matches = [c for c, p in rows if mentions_contract(receipt.purpose, c.contract_number)]
        # Versions with the same number are deliberately ambiguous.
        reason = 'unknown_payer' if not rows else 'ambiguous_or_missing_contract'
        contract_id = matches[0].id if len(matches) == 1 else None
        invoice_rows = (await session.execute(select(AccountingDocument, Contract, Project).select_from(AccountingDocument)
            .join(Contract, Contract.id == AccountingDocument.contract_id).join(Project, Project.id == Contract.project_id)
            .where(AccountingDocument.document_type == AccountingDocumentType.INVOICE,
                   AccountingDocument.obligation_id.is_not(None), Contract.status == ContractStatus.SIGNED, *scope))).all()
        candidates = [dict(id=d.id, number=d.number, contract_id=c.id, obligation_id=d.obligation_id,
                           payer_inn=p.inn, currency=c.currency, status=d.status.value) for d,c,p in invoice_rows]
        invoice, invoice_review = select_invoice_reference(receipt, candidates, [c.id for c in matches])
        if invoice_review:
            contract_id, reason = None, invoice_review
        elif invoice:
            contract_id = invoice['contract_id']
        if force_review:
            contract_id, reason = None, force_review
        if contract_id and context_contract_id and contract_id != context_contract_id:
            contract_id, reason = None, 'conflicting_contract'
        payment = InvoiceAndPayment(bank_operation_id=receipt.operation_id, payer_name=receipt.payer_name,
            payer_inn=receipt.payer_inn, amount=receipt.amount, currency=receipt.currency,
            payment_date=receipt.payment_date, status=PaymentRecordStatus.MANUAL_REVIEW, ledger_version=1,
            distribution_json={'source': source, 'purpose': receipt.purpose, 'bank_identity': bank_identity,
                               'contract_id': context_contract_id, 'reason': reason, 'allocations': [], 'excess': '0.00'})
        session.add(payment)
        await session.flush()
        if contract_id:
            # Missing/invalid schedules remain in the owner's review queue.
            schedules = list((await session.scalars(select(Obligation).where(Obligation.contract_id == contract_id))).all())
            if schedules and all(o.currency == receipt.currency for o in schedules):
                await self.apply(session, actor, payment, contract_id, reason='invoice_match' if invoice else 'unambiguous_match',
                                 invoice=invoice)
            else:
                payment.distribution_json = {**payment.distribution_json, 'reason': 'missing_or_invalid_schedule'}
        if payment.status == PaymentRecordStatus.MANUAL_REVIEW:
            await self.notify(session, payment, None, None, review=True)
        self.audit(session, actor, 'bank_receipt_registered', payment.id, payment.status.value)
        return payment

    async def apply(self, session, actor, payment, contract_id, *, reason, invoice=None):
        contract, project, obligations = await self.contract(session, contract_id)
        if payment.currency != contract.currency:
            raise ValueError('Валюта платежа и договора различается.')
        targets = obligations
        if invoice:
            targets = [o for o in obligations if o.id == invoice['obligation_id']]
            if not targets:
                raise ValueError('Счёт связан с недоступным обязательством.')
            payment.invoice_number = invoice['number']
            payment.distribution_json = {**payment.distribution_json, 'invoice_id': invoice['id']}
        allocations, excess = allocate(payment.amount, targets)
        by_id = {o.id: o for o in obligations}
        for key, amount in allocations:
            by_id[key].amount_paid += amount
            linked_invoice = invoice['id'] if invoice else await session.scalar(select(AccountingDocument.id).where(
                AccountingDocument.obligation_id==key,AccountingDocument.document_type==AccountingDocumentType.INVOICE,
                AccountingDocument.status=='issued'))
            session.add(PaymentAllocation(payment_id=payment.id,obligation_id=key,
                invoice_id=linked_invoice,amount=amount))
            self.audit(session, actor, 'bank_obligation_paid', payment.id, 'success', f'obligation={key};amount={amount}')
        payment.obligation_id = allocations[0][0] if allocations else targets[0].id
        payment.status = PaymentRecordStatus.CONFIRMED
        payment.ledger_version = 1
        payment.distribution_json = {**payment.distribution_json, 'contract_id': contract_id,
            'allocations': [{'obligation_id': key, 'amount': str(amount)} for key, amount in allocations],
            'excess': str(excess), 'reason': reason, 'confirmed_by': actor.id if actor else None, 'confirmation_method': reason}
        contract.last_payment_date = max(filter(None, [contract.last_payment_date, payment.payment_date]))
        await self.refresh(session, project)
        await self.notify(session, payment, contract, project)
        self.audit(session, actor, 'bank_payment_confirmed', payment.id, 'success', reason)

    def result(self, payment, duplicate=False):
        details = payment.distribution_json or {}
        if details.get('rejected'):
            return f'ДЕМО · поступление ID {payment.id} отклонено собственником. Деньги не зачислены. Учтено возвратов: {details.get("refunded", "0.00")} ₽.'
        confirmed = payment.status in (PaymentRecordStatus.CONFIRMED,PaymentRecordStatus.REFUNDED)
        allocated = Decimal(details.get('net_allocated',str(sum((Decimal(a["amount"]) for a in details.get("allocations", [])), ZERO))))
        label = 'ДЕМО · ' if details.get('source')=='bank_simulation' else ''
        return (('Повтор: деньги второй раз не учитывались.\n' if duplicate else '') +
                f'{label}Поступление ID {payment.id}\nОперация: {payment.bank_operation_id}\n'
                f'Плательщик: {payment.payer_name or "не указан"} · ИНН {payment.payer_inn or "не указан"}\n'
                f'Сумма: {payment.amount:.2f} {payment.currency} · дата: {payment.payment_date}\n'
                f'Назначение: {details.get("purpose", "—")}\n' +
                (f'Учтено по графику: {allocated:.2f} ₽\n'
                 f'Учтено возвратов: {details.get("refunded", "0.00")} ₽\n'
                 f'Нераспределённая переплата: {details.get("excess", "0.00")} ₽.\n'
                 'Уведомления поставлены в очередь; Sheets обновляется фоновым процессом.' if confirmed else
                 f'Требуется решение собственника: {details.get("reason")}. Деньги не зачислены. /payments'))

    async def notify(self, session, payment, contract, project, *, review=False):
        users = list((await session.scalars(select(User).where(User.is_active, User.role != UserRole.DISABLED))).all())
        responsible = set()
        if project:
            responsible.add(project.assigned_sales_id)
            responsible.update((await session.scalars(select(ContractService.responsible_user_id).where(ContractService.contract_id == contract.id))).all())
        balance_text = ''
        if contract:
            rows = list((await session.scalars(select(Obligation).where(Obligation.contract_id == contract.id))).all())
            paid, remaining, debt = balances(rows, business_today())
            balance_text = f'\nИтого по графику: учтено {paid:.2f} ₽; осталось {remaining:.2f} ₽; просрочено {debt:.2f} ₽.'
        for user in users:
            allowed = user.role == UserRole.OWNER or (not review and user.id in responsible and
                (user.role == UserRole.PM or (user.role == UserRole.SALES and user.id == project.assigned_sales_id)))
            if allowed:
                session.add(PaymentNotification(payment_id=payment.id, user_id=user.id,
                    project_id=project.id if project else None, kind='review' if review else 'confirmed',
                    body=(f'{"ДЕМО · " if (payment.distribution_json or {}).get("source")=="bank_simulation" else ""}{"Спорное поступление" if review else "Оплата учтена"}\n' +
                          (f'Договор № {contract.contract_number}\n' if contract else '') + self.result(payment) + balance_text)))

    async def reviews(self, telegram_id, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_reviews') as (session, actor):
            rows = (await session.scalars(select(InvoiceAndPayment).where(
                InvoiceAndPayment.status == PaymentRecordStatus.MANUAL_REVIEW,
                InvoiceAndPayment.distribution_json['rejected'].as_boolean().is_distinct_from(True),
                InvoiceAndPayment.bank_operation_id.like('demo:%')).order_by(InvoiceAndPayment.id.desc()).limit(15))).all()
            return Screen('Спорные демо-поступления (последние 15).\n'
                          'Открыть конкретное: /bank_payment ID.\n'
                          'Распределить по счетам с основанием: /allocate_payment ID_платежа\n'
                          'Отклонить без зачисления: /bank_reject ID_платежа',
                          tuple((f'ID {p.id} · {p.amount:.2f} ₽ · {p.payer_name}'[:60], f'bank:payment:{p.id}') for p in rows))

    async def payment(self, telegram_id, payment_id, *, private=True, repeat=False):
        async with self.transaction(telegram_id, private, 'bank_demo_repeat' if repeat else 'bank_demo_payment') as (session, actor):
            payment = await self.demo_payment(session, payment_id)
            if repeat:
                self.audit(session, actor, 'bank_duplicate_ignored', payment.id, 'duplicate')
            if not repeat and payment.status == PaymentRecordStatus.MANUAL_REVIEW and not (payment.distribution_json or {}).get('rejected'):
                return Screen(self.result(payment) + '\nДля ручного зачёта укажите счета, суммы и основание, затем подтвердите предварительный просмотр.',
                    (('Распределить по счетам / учесть возврат',f'settle:view:{payment.id}'),
                     ('Отклонить без зачисления',f'bank:reject:{payment.id}')))
            return Screen(self.result(payment) + '\nВыберите договор для ручного зачёта (проверяйте юрлицо).\n'
                    'Другой договор: /bank_confirm ID_платежа ID_договора',
                    tuple([('Распределить по счетам / учесть возврат', f'settle:view:{payment.id}')] + [(f'Зачесть в № {c.contract_number} · ID {c.id}'[:60], f'bank:approve:{payment.id}:{c.id}') for c in candidates] +
                          [('Отклонить без зачисления', f'bank:reject:{payment.id}')]))
            return Screen(self.result(payment, duplicate=repeat),(('Распределение и возвраты',f'settle:view:{payment.id}'),))

    async def demo_payment(self, session, key):
        payment = await session.get(InvoiceAndPayment, key, with_for_update=True)
        if not payment or not (payment.bank_operation_id or '').startswith('demo:'):
            raise ValueError('Демо-поступление не найдено.')
        return payment

    async def resolve(self, telegram_id, payment_id, contract_id=None, *, private=True, reject=False):
        async with self.transaction(telegram_id, private, 'bank_demo_resolve') as (session, actor):
            payment = await self.demo_payment(session, payment_id)
            if payment.status != PaymentRecordStatus.MANUAL_REVIEW or (payment.distribution_json or {}).get('rejected'):
                return 'Решение уже принято. Повторное зачисление не выполняется.'
            if reject:
                # REFUNDED would falsely claim an actual bank refund.
                payment.distribution_json = {**payment.distribution_json, 'rejected': True, 'reviewed_by': actor.id, 'reason': 'owner_rejected'}
                self.audit(session, actor, 'bank_review_rejected', payment.id, 'success')
                return 'Поступление отклонено в учёте. Денежный возврат не выполнялся.'
            return Screen('Для ручного зачёта теперь нужны явные суммы по счетам и основание. Откройте поступление и подтвердите новое распределение.',
                (('Открыть распределение',f'settle:view:{payment.id}'),))

    async def check(self, telegram_id, contract_id, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_no_payment') as (session, actor):
            contract, project, obligations = await self.contract(session, contract_id)
            await self.refresh(session, project)
            self.audit(session, actor, 'bank_debt_recalculated', None, 'success', f'project={project.id}')
            _, remaining, debt = balances(obligations, business_today())
            return (f'Поступлений не создано. Договор № {contract.contract_number}\n'
                    f'Остаток: {remaining:.2f} ₽; просрочено на {business_today()}: {debt:.2f} ₽.\n'
                    'Будущие платежи не считаются просроченными. Статусы обновлены в БД; Sheets — фоновая выгрузка.')

    async def account(self, telegram_id, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_account_monitor') as (session, actor):
            account = await session.get(DemoBankAccount, 1)
            state = await session.get(BankPollState, 1)
            count = await session.scalar(select(func.count()).select_from(DemoBankOperation))
            seen = await session.scalar(select(func.count()).select_from(DemoBankOperation).join(
                InvoiceAndPayment, InvoiceAndPayment.bank_operation_id == DemoBankOperation.operation_id))
            stamp = lambda value: value.strftime('%d.%m.%Y %H:%M:%S UTC') if value else 'ещё не выполнялось'
            known_balance = f'{state.last_balance:.2f} ₽' if state.last_balance is not None else 'ещё не получен'
            status = 'Ошибка: ' + state.error_code if state.error_code else 'Успешно' if state.last_success_at else 'Ожидает первого чтения'
            return Screen(f'Мониторинг тестового банковского счёта {account.account_number}\n'
                f'Валюта: {account.currency}\nПоследний полученный баланс: {known_balance}\n'
                f'Последнее чтение: {stamp(state.last_success_at)}\nПоследняя попытка: {stamp(state.last_attempt_at)}\n'
                f'Состояние: {status}\nСледующий опрос: {stamp(state.next_attempt_at) if account.auto_poll else "автоопрос на паузе"}\n'
                f'Эмулятор API: {"доступен" if account.is_online else "недоступен"}\n'
                f'Автоопрос: {"включён" if account.auto_poll else "на паузе"}\n'
                f'Операций в тестовом банке: {count}; прочитано ботом: {seen}; ещё не прочитано: {count - seen}.\n'
                'Баланс счёта включает все поступления, даже спорные; это не сумма оплаченных договоров.\n'
                'Новых операций нет — оплаты и остатки договоров не меняются.', (
                ('Прочитать выписку сейчас', 'bank:sync'), ('Посмотреть выписку', 'bank:statement'),
                ('Повторно прочитать выписку с начала', 'bank:replay'),
                ('Приостановить автоопрос', 'bank:control:pause'), ('Включить автоопрос', 'bank:control:resume'),
                ('Имитировать недоступность API банка', 'bank:control:offline'), ('Восстановить API банка', 'bank:control:online'),
                ('Обновить состояние', 'bank:account')))

    async def statement(self, telegram_id, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_statement_view') as (session, actor):
            account = await session.get(DemoBankAccount, 1)
            if not account.is_online:
                return Screen('API тестового банка недоступен. Новая выписка не получена. Последнее успешное чтение: /bank_account.',
                              (('Состояние счёта', 'bank:account'),))
            rows = (await session.scalars(select(DemoBankOperation).order_by(DemoBankOperation.id.desc()).limit(15))).all()
            balance = await session.scalar(select(func.coalesce(func.sum(DemoBankOperation.amount), ZERO)))
            lines = [f'Выписка тестового банка · {account.account_number}\nБаланс: {balance:.2f} RUB\nПоследние 15 поступлений:']
            for op in rows:
                payment = await session.scalar(select(InvoiceAndPayment).where(InvoiceAndPayment.bank_operation_id == op.operation_id))
                status = ('ещё не прочитано ботом' if payment is None else 'полностью возвращено (учёт по решению собственника)'
                    if payment.status==PaymentRecordStatus.REFUNDED else 'отклонено собственником' if (payment.distribution_json or {}).get('rejected')
                    else 'учтено' if payment.status==PaymentRecordStatus.CONFIRMED else 'передано собственнику')
                if payment and (payment.distribution_json or {}).get('refunded'):
                    status += f'; учтено возвратов {(payment.distribution_json or {})["refunded"]} ₽'
                lines.append(f'{op.operation_id}\n{op.payment_date} · +{op.amount:.2f} {op.currency}\n'
                             f'{op.payer_name}, ИНН {op.payer_inn}\n{op.purpose}\nОбработка: {status}')
            return Screen('\n\n'.join(lines), (('Прочитать выписку в учёт', 'bank:sync'), ('Состояние счёта', 'bank:account')))

    async def control(self, telegram_id, action, *, private=True):
        async with self.transaction(telegram_id, private, 'bank_demo_control') as (session, actor):
            account = await session.get(DemoBankAccount, 1, with_for_update=True)
            if action in {'online', 'offline'}:
                account.is_online = action == 'online'
            elif action in {'pause', 'resume'}:
                account.auto_poll = action == 'resume'
            else:
                raise ValueError('Неизвестный режим банка.')
            self.audit(session, actor, 'bank_demo_control_changed', None, 'success', action)
        return await self.account(telegram_id, private=private)

    async def sync(self, telegram_id, *, private=True, replay=False):
        async with self.transaction(telegram_id, private, 'bank_demo_replay' if replay else 'bank_demo_manual_poll') as (session, actor):
            if replay:
                state = await session.get(BankPollState, 1, with_for_update=True)
                state.cursor = '0'
                state.next_attempt_at = None
        if self.poller is None:
            from src.services.bank_polling import BankStatementWorker
            self.poller = BankStatementWorker(self.sessions, self)
        # Bounded manual read; ordinary background polling continues remaining pages.
        for _ in range(10):
            if not await self.poller.run_once(force=True):
                break
        return await self.account(telegram_id, private=private)
