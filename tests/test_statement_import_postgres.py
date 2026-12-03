"""Owner file confirmation, atomic posting, duplicates and outgoing-refund evidence."""
from datetime import timedelta
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import func,select
    from tests import test_sheets_sync_postgres as fixtures
    from tests.test_statement_file import OWN,PAYER,OTHER_OWN,file_1c,document,csv_rows
    from src.integrations.bank_simulation import business_today
    from src.integrations.statement_file import StatementFileError
    from src.integrations.payment_settlement import SettlementError,signature
    from src.models import (AgencyLegalEntity,AuditLog,BankPollState,Contract,InvoiceAndPayment,Obligation,
        PaymentAllocation,PaymentDecision,PaymentNotification,PaymentRefund,PaymentStatus,Project,
        StatementImport,StatementOperation,User,UserRole)
    from src.services.bank_simulation import BankSimulationService
    from src.services.payment_settlement import PaymentSettlementService
    from src.services.statement_import import StatementImportService


@unittest.skipUnless(URL,'TEST_DATABASE_URL is required; disposable PostgreSQL schema only')
class StatementImportPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        self.today=business_today()
        self.bank=BankSimulationService(self.sessions,enabled=False)
        self.imports=StatementImportService(self.sessions,self.bank)
        self.settlements=PaymentSettlementService(self.sessions,self.bank)
        async with self.sessions.begin() as session:
            agency=AgencyLegalEntity(name='Synthetic agency',inn='0123456780',signer_name='Synthetic signer',bank_details={'account':OWN})
            session.add_all([agency,User(telegram_id=901,full_name='Synthetic sales',role=UserRole.SALES),
                User(telegram_id=902,full_name='Synthetic PM',role=UserRole.PM),User(telegram_id=903,full_name='Synthetic disabled',role=UserRole.DISABLED)])
            await session.flush();self.agency_id=agency.id
            contract=await session.get(Contract,self.contract_id);contract.executor_legal_entity_id=agency.id
            self.number=contract.contract_number
            stage=Obligation(contract_id=contract.id,stage_name='Synthetic stage',due_date=self.today-timedelta(days=1),
                amount_due=Decimal('3000'),amount_paid=0,currency='RUB')
            session.add(stage);await session.flush();self.stage_id=stage.id

    async def cleanup_database(self):await fixtures.SheetsPostgresTests.cleanup_database(self)

    def content(self,documents=None):
        data=file_1c(documents or [document(НазначениеПлатежа=f'Оплата по договору № {self.number}')])
        return data.replace(b'18.11.2026',(self.today-timedelta(days=1)).strftime('%d.%m.%Y').encode()).replace(
            b'19.11.2026',self.today.strftime('%d.%m.%Y').encode())

    async def preview(self,content=None,name='statement.txt'):
        return await self.imports.preview(100,self.agency_id,content or self.content(),name)

    async def confirm(self,key):
        async with self.sessions() as session:token=signature((await session.get(StatementImport,key)).snapshot_json)
        return await self.imports.confirm(100,key,token)

    async def paid(self):
        async with self.sessions() as session:return (await session.get(Obligation,self.stage_id)).amount_paid

    async def incoming(self):
        key=await self.preview();await self.confirm(key)
        async with self.sessions() as session:
            p=await session.scalar(select(InvoiceAndPayment));a=await session.scalar(select(PaymentAllocation))
            return p.id,a.id

    async def test_import_requires_confirmation_and_works_without_simulation_or_api(self):
        key=await self.preview();self.assertEqual(await self.paid(),0)
        await self.confirm(key);self.assertEqual(await self.paid(),Decimal('1000.25'))
        async with self.sessions() as session:
            p=await session.scalar(select(InvoiceAndPayment))
            self.assertEqual(p.distribution_json['source'],'statement_file')
            self.assertEqual(p.distribution_json['bank_identity']['agency_id'],self.agency_id)
            self.assertEqual((await session.get(StatementImport,key)).status,'applied')
            self.assertEqual((await session.get(BankPollState,1)).cursor,'0')
            self.assertIsNone((await session.get(BankPollState,1)).last_success_at)

    async def test_repeat_file_and_repeated_button_do_not_credit_twice(self):
        key=await self.preview();await self.confirm(key);await self.confirm(key)
        same=await self.preview(name='renamed.txt');self.assertEqual(same,key)
        self.assertEqual(await self.paid(),Decimal('1000.25'))
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)),1)
            self.assertEqual(await session.scalar(select(func.count()).select_from(StatementOperation)),1)

    async def test_cross_format_and_overlapping_exports_reuse_bank_document_identity(self):
        key=await self.preview();await self.confirm(key)
        from src.integrations.statement_file import table_rows
        row=table_rows(csv_rows(),'.csv')[1]
        row[2]=(self.today-timedelta(days=1)).strftime('%d.%m.%Y');row[3]=self.today.strftime('%d.%m.%Y')
        row[12]=f'Оплата по договору № {self.number}'
        key2=await self.preview(csv_rows([row]),'another.csv');await self.confirm(key2)
        self.assertEqual(await self.paid(),Decimal('1000.25'))
        async with self.sessions() as session:
            self.assertEqual((await session.get(StatementImport,key2)).result_json['duplicates'],1)

    async def test_unknown_payer_is_reviewed_not_assigned_by_name(self):
        key=await self.preview(self.content([document(ПлательщикИНН='0',НазначениеПлатежа=f'Оплата по договору № {self.number}')]))
        await self.confirm(key);self.assertEqual(await self.paid(),0)
        async with self.sessions() as session:
            self.assertEqual((await session.scalar(select(InvoiceAndPayment))).status.value,'manual_review')

    async def test_owner_private_group_staff_unknown_and_disabled_controls(self):
        for uid in (901,902,903,999):
            with self.assertRaises(PermissionError):await self.imports.preview(uid,self.agency_id,self.content(),'file.txt')
            with self.assertRaises(PermissionError):await self.imports.accounts(uid)
        with self.assertRaises(PermissionError):await self.imports.preview(100,self.agency_id,self.content(),'file.txt',private=False)
        self.assertEqual(await self.paid(),0)
        async with self.sessions() as session:
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result=='denied')),0)

    async def test_changed_bank_document_is_a_conflict_not_a_second_receipt(self):
        key=await self.preview();await self.confirm(key)
        with self.assertRaises(StatementFileError):
            await self.preview(self.content([document(Сумма='1000.26',НазначениеПлатежа=f'Оплата по договору № {self.number}')]))
        self.assertEqual(await self.paid(),Decimal('1000.25'))

    async def test_second_row_failure_rolls_back_all_money_rows_and_keeps_retryable_preview(self):
        key=await self.preview(self.content([document(НазначениеПлатежа=f'Оплата по договору № {self.number}'),
            document(Номер='43',НазначениеПлатежа=f'Оплата по договору № {self.number}')]))
        ingest=self.bank.ingest;calls=0
        async def fail_second(*args,**kwargs):
            nonlocal calls
            calls+=1
            if calls==2:raise RuntimeError('Synthetic second-row failure')
            return await ingest(*args,**kwargs)
        with patch.object(self.bank,'ingest',side_effect=fail_second):
            with self.assertRaises(RuntimeError):await self.confirm(key)
        self.assertEqual(await self.paid(),0)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)),0)
            self.assertEqual((await session.get(StatementImport,key)).status,'preview')
        await self.confirm(key);self.assertEqual(await self.paid(),Decimal('2000.50'))

    async def test_source_account_and_own_inn_are_verified_again_at_confirmation(self):
        key=await self.preview()
        async with self.sessions.begin() as session:
            (await session.get(AgencyLegalEntity,self.agency_id)).bank_details={'account':OTHER_OWN}
        with self.assertRaises(StatementFileError):await self.confirm(key)
        self.assertEqual(await self.paid(),0)

    async def test_receipt_is_not_automatically_matched_to_another_agency_contract(self):
        async with self.sessions.begin() as session:
            wrong=AgencyLegalEntity(name='Synthetic different agency',inn='0123456799',signer_name='Synthetic signer',bank_details={'account':OTHER_OWN})
            session.add(wrong);await session.flush()
            (await session.get(Contract,self.contract_id)).executor_legal_entity_id=wrong.id
        key=await self.preview();await self.confirm(key);self.assertEqual(await self.paid(),0)

    async def test_outgoing_is_recorded_but_does_not_automatically_reduce_paid_amount(self):
        await self.incoming()
        row=document(Номер='50',ПлательщикСчет=OWN,ПолучательСчет=PAYER,ПлательщикИНН='0123456780',ПолучательИНН='0123456789',
            ДатаПоступило='',ДатаСписано='19.11.2026',Сумма='500.00')
        key=await self.preview(self.content([row]));await self.confirm(key)
        self.assertEqual(await self.paid(),Decimal('1000.25'))
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentRefund)),0)
            self.assertEqual((await session.scalar(select(StatementOperation).where(StatementOperation.direction=='debit'))).status,'debit_review')

    async def test_refund_uses_fixed_statement_id_date_and_exact_amount_and_is_replay_safe(self):
        payment,allocation=await self.incoming()
        row=document(Номер='50',ПлательщикСчет=OWN,ПолучательСчет=PAYER,ПлательщикИНН='0123456780',ПолучательИНН='0123456789',
            ДатаПоступило='',ДатаСписано='19.11.2026',Сумма='500.00')
        key=await self.preview(self.content([row]));await self.confirm(key)
        async with self.sessions() as session:
            op=await session.scalar(select(StatementOperation).where(StatementOperation.direction=='debit'));op_id=op.id
        with self.assertRaises(SettlementError):
            await self.settlements.preview(100,payment,'refund',f'зачёт {allocation} = 499\nоснование = Возврат по выписке',uuid4().hex,statement_operation_id=op_id)
        screen=await self.settlements.preview(100,payment,'refund',f'зачёт {allocation} = 500\nоснование = Возврат по выписке, получатель сверён',uuid4().hex,statement_operation_id=op_id)
        callback=next(c for _,c in screen.buttons if c.startswith('settle:confirm:'));_,_,decision,token=callback.split(':')
        await self.settlements.confirm(100,int(decision),token);await self.settlements.confirm(100,int(decision),token)
        self.assertEqual(await self.paid(),Decimal('500.25'))
        async with self.sessions() as session:
            self.assertEqual((await session.get(StatementOperation,op_id)).status,'refund_linked')
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentRefund)),1)
        await self.confirm(key);self.assertEqual(await self.paid(),Decimal('500.25'))

    async def test_bank_expense_can_be_ignored_without_changing_client_payment(self):
        row=document(Номер='50',ПлательщикСчет=OWN,ПолучательСчет=PAYER,ПлательщикИНН='0123456780',ПолучательИНН='0123456789',
            ДатаПоступило='',ДатаСписано='19.11.2026',Сумма='500.00')
        key=await self.preview(self.content([row]));await self.confirm(key)
        async with self.sessions() as session:op=await session.scalar(select(StatementOperation))
        screen=await self.imports.action_preview(100,op.id,'ignore')
        callback=screen.buttons[0][1].split(':');await self.imports.decide(100,op.id,'ignore',callback[-1])
        self.assertEqual(await self.paid(),0)
        async with self.sessions() as session:self.assertEqual((await session.get(StatementOperation,op.id)).status,'ignored')
        await self.imports.decide(100,op.id,'restore')

    async def test_manual_refund_before_file_is_matched_without_a_second_debit(self):
        payment,allocation=await self.incoming()
        text=f'операция = BANK-REF-1\nдата = {self.today:%d.%m.%Y}\nзачёт {allocation} = 500\nоснование = Возврат вне бота уже выполнен'
        screen=await self.settlements.preview(100,payment,'refund',text,uuid4().hex)
        cb=next(c for _,c in screen.buttons if c.startswith('settle:confirm:')).split(':')
        await self.settlements.confirm(100,int(cb[2]),cb[3])
        out=document(Номер='50',Сумма='500.00',ПлательщикСчет=OWN,ПолучательСчет=PAYER,
            ПлательщикИНН='0123456780',ПолучательИНН='0123456789',ДатаПоступило='',ДатаСписано='19.11.2026',
            ИдентификаторОперации='BANK-REF-1')
        key=await self.preview(self.content([out]));await self.confirm(key)
        self.assertEqual(await self.paid(),Decimal('500.25'))
        async with self.sessions() as session:
            op=await session.scalar(select(StatementOperation).where(StatementOperation.direction=='debit'))
            self.assertEqual(op.status,'refund_linked')
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentRefund)),1)

    async def test_later_native_id_enrichment_finds_a_previously_manual_refund(self):
        payment,allocation=await self.incoming()
        out=document(Номер='50',Сумма='500.00',ПлательщикСчет=OWN,ПолучательСчет=PAYER,
            ПлательщикИНН='0123456780',ПолучательИНН='0123456789',ДатаПоступило='',ДатаСписано='19.11.2026')
        key=await self.preview(self.content([out]));await self.confirm(key)
        text=f'операция = BANK-REF-LATER\nдата = {self.today:%d.%m.%Y}\nзачёт {allocation} = 500\nоснование = Возврат учтён до получения банковского ID в файле'
        screen=await self.settlements.preview(100,payment,'refund',text,uuid4().hex)
        cb=next(c for _,c in screen.buttons if c.startswith('settle:confirm:')).split(':')
        await self.settlements.confirm(100,int(cb[2]),cb[3])
        enriched=out.replace('КонецДокумента','ИдентификаторОперации=BANK-REF-LATER\nКонецДокумента')
        key2=await self.preview(self.content([enriched]));await self.confirm(key2)
        self.assertEqual(await self.paid(),Decimal('500.25'))
        async with self.sessions() as session:
            op=await session.scalar(select(StatementOperation).where(StatementOperation.direction=='debit'))
            self.assertIsNotNone(op.possible_refund_id)
        with self.assertRaises(SettlementError):
            await self.settlements.context(100,payment,'refund',statement_operation_id=op.id)

    async def test_exports_include_confirmed_file_history_without_raw_file_payload(self):
        key=await self.preview();await self.confirm(key)
        snapshot=await self.repo.snapshot()
        self.assertEqual(len(snapshot['Импорт выписок']),1)
        self.assertEqual(len(snapshot['Операции выписок']),1)
        self.assertEqual(snapshot['Импорт выписок'][0]['account_suffix'],'0001')
        self.assertNotIn('snapshot_json',snapshot['Операции выписок'][0])
