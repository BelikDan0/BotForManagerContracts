from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.bank_simulation import Receipt
from src.integrations.invoices import (InvoiceInputError, W, build_invoice_snapshot, invoice_lines,
    payment_purpose, render_invoice_docx, select_invoice_reference, snapshot_signature, tax_code, tax_values)


def data():
    return dict(contract=Obj(id=1, contract_number='SYN-1', version=1, agreement_date=date(2026,1,1),
                            currency='RUB', subject='Синтетические услуги'),
        obligation=Obj(id=11, stage_name='Синтетический аванс', amount_due=Decimal('30000'), amount_paid=Decimal('20000'),
                       currency='RUB', due_date=date(2026,11,20), period_start=date(2026,11,1), period_end=date(2026,11,30)),
        customer=Obj(legal_entity_name='ООО Синтетический заказчик', inn='0123456789', kpp='012345678', address='Тест 1', signer_name='Тест'),
        executor=Obj(name='ООО Синтетический исполнитель', inn='0123456780', kpp='012345678', address='Тест 2', signer_name='Тест',
                     bank_details={'bank_name':'Синтетический банк','account':'00123456789012345678','bik':'001234567',
                                   'correspondent_account':'00123456789012345679'}),
        tax='none', issued_date=date(2026,11,16))


class InvoiceRulesTests(unittest.TestCase):
    def test_stage_balance_without_new_accrual(self):
        values=data(); snapshot=build_invoice_snapshot(**values)
        self.assertEqual(snapshot['amount'], '10000.00')
        self.assertEqual(values['obligation'].amount_due, Decimal('30000'))
        self.assertEqual(values['obligation'].amount_paid, Decimal('20000'))

    def test_paid_stage_cannot_be_invoiced(self):
        values=data(); values['obligation'].amount_paid=Decimal('30000')
        with self.assertRaises(InvoiceInputError): build_invoice_snapshot(**values)

    def test_overpaid_stage_cannot_be_invoiced(self):
        values=data(); values['obligation'].amount_paid=Decimal('30001')
        with self.assertRaises(InvoiceInputError): build_invoice_snapshot(**values)

    def test_tax_is_explicit_and_included_in_total(self):
        self.assertEqual(tax_code('20,00%'), 'inc20_00')
        tax=tax_values('inc20_00', Decimal('12000'))
        self.assertEqual(tax['amount'], '2000.00')
        self.assertIn('В том числе', tax['label'])
        self.assertEqual(tax_values('none', Decimal('12000'))['label'], 'Без НДС')

    def test_zero_tax_is_different_from_no_vat(self):
        self.assertNotEqual(tax_values('inc0_00', Decimal('10'))['label'], tax_values('none', Decimal('10'))['label'])

    def test_arbitrary_owner_rate_and_kopeck_rounding(self):
        self.assertEqual(tax_values(tax_code('7'), Decimal('107'))['amount'], '7.00')
        self.assertEqual(tax_values(tax_code('20'), Decimal('.03'))['amount'], '0.01')

    def test_invalid_tax(self):
        for value in ['-1','101','NaN','Infinity','1.001','abc','']:
            with self.subTest(value=value), self.assertRaises(InvoiceInputError): tax_code(value)
        with self.assertRaises(InvoiceInputError): tax_values('invalid', Decimal('10'))

    def test_missing_bank_data_stops_creation(self):
        values=data(); values['executor'].bank_details['account']=''
        with self.assertRaisesRegex(InvoiceInputError, 'расчётный счёт'): build_invoice_snapshot(**values)

    def test_leading_zeroes_preserved(self):
        snapshot=build_invoice_snapshot(**data())
        self.assertEqual(snapshot['bank']['account'], '00123456789012345678')
        self.assertEqual(snapshot['bank']['bik'], '001234567')

    def test_currency_mismatch_is_not_silently_converted(self):
        values=data(); values['obligation'].currency='USD'
        with self.assertRaises(InvoiceInputError): build_invoice_snapshot(**values)

    def test_event_date_is_not_invented(self):
        values=data(); values['obligation'].due_date=None
        snapshot=build_invoice_snapshot(**values); snapshot['number']='СЧ-2026-000001'
        self.assertIn('Срок оплаты: по условиям договора', invoice_lines(snapshot))

    def test_signature_detects_payment_bank_tax_and_date_changes(self):
        original=build_invoice_snapshot(**data())
        for change in ('amount', 'bank', 'tax', 'date'):
            values=data()
            if change=='amount': values['obligation'].amount_paid+=Decimal('1')
            if change=='bank': values['executor'].bank_details['account']='00123456789012345677'
            if change=='tax': values['tax']='inc20_00'
            if change=='date': values['issued_date']=date(2026,11,17)
            self.assertNotEqual(snapshot_signature(original), snapshot_signature(build_invoice_snapshot(**values)))

    def test_snapshot_does_not_follow_mutated_requisites(self):
        values=data(); snapshot=build_invoice_snapshot(**values)
        values['executor'].bank_details['account']='00123456789012345677'
        values['customer'].legal_entity_name='Изменённое имя'
        self.assertEqual(snapshot['bank']['account'], '00123456789012345678')
        self.assertEqual(snapshot['customer']['name'], 'ООО Синтетический заказчик')

    def test_docx_is_valid_package_with_invoice_data(self):
        snapshot=build_invoice_snapshot(**data()); snapshot['number']='СЧ-2026-000001'
        with TemporaryDirectory() as directory:
            path=render_invoice_docx(snapshot, Path(directory)/'invoice.docx')
            with ZipFile(path) as archive:
                self.assertIsNone(archive.testzip())
                xml=ET.fromstring(archive.read('word/document.xml'))
                text=' '.join(t.text or '' for t in xml.iter(f'{{{W}}}t'))
                for value in [snapshot['number'],snapshot['bank']['account'],snapshot['amount'],snapshot['subject'], 'Без НДС']:
                    self.assertIn(value, text)
                self.assertEqual(len(list(xml.iter(f'{{{W}}}tbl'))), 1)
                self.assertEqual(len(list(xml.iter(f'{{{W}}}gridCol'))), 6)

    def test_docx_xml_escapes_user_text(self):
        snapshot=build_invoice_snapshot(**data()); snapshot['number']='СЧ-1'
        snapshot['subject']='Услуга <тест> & проверка'
        with TemporaryDirectory() as directory:
            path=render_invoice_docx(snapshot, Path(directory)/'invoice.docx')
            with ZipFile(path) as archive:
                xml=ET.fromstring(archive.read('word/document.xml'))
                text=' '.join(t.text or '' for t in xml.iter(f'{{{W}}}t'))
                self.assertIn(snapshot['subject'], text)


class InvoicePaymentMatchingTests(unittest.TestCase):
    def setUp(self):
        self.row=dict(id=1, number='СЧ-2026-000001', contract_id=1, obligation_id=11,
                      payer_inn='0123456789', currency='RUB', status='issued')

    def receipt(self, purpose, inn='0123456789'):
        return Receipt('demo:custom:synthetic', 'Synthetic', inn, Decimal('100'), date(2026,11,16), purpose)

    def test_number_matches_invoice_without_contract_hint(self):
        row,reason=select_invoice_reference(self.receipt('Оплата по счёту № СЧ-2026-000001'), [self.row])
        self.assertEqual(row['obligation_id'],11); self.assertIsNone(reason)

    def test_purpose_from_issued_snapshot_matches(self):
        snapshot=build_invoice_snapshot(**data()); snapshot['number']=self.row['number']
        row,reason=select_invoice_reference(self.receipt(payment_purpose(snapshot)), [self.row], [1])
        self.assertEqual(row,self.row); self.assertIsNone(reason)

    def test_invoice_of_different_payer_not_automatically_applied(self):
        row,reason=select_invoice_reference(self.receipt('Счёт № СЧ-2026-000001', '0000000000'), [self.row])
        self.assertIsNone(row); self.assertEqual(reason,'invoice_payer_mismatch')

    def test_multiple_invoices_need_review(self):
        second={**self.row,'id':2,'number':'СЧ-2026-000002'}
        row,reason=select_invoice_reference(self.receipt('Счета СЧ-2026-000001 и СЧ-2026-000002'), [self.row,second])
        self.assertIsNone(row); self.assertEqual(reason,'ambiguous_invoice')

    def test_plural_invoice_reference_requires_review_even_when_only_one_invoice_is_known(self):
        row,reason=select_invoice_reference(self.receipt('Оплата по счетам СЧ-2026-000001 и НЕИЗВЕСТЕН'),[self.row],[1])
        self.assertIsNone(row);self.assertEqual(reason,'ambiguous_invoice')

    def test_unknown_invoice_not_allocated_by_contract_hint(self):
        row,reason=select_invoice_reference(self.receipt('По счёту № НЕИЗВЕСТЕН по договору № SYN-1'), [self.row],[1])
        self.assertIsNone(row); self.assertEqual(reason,'invoice_not_found')

    def test_conflicting_contract_requires_review(self):
        row,reason=select_invoice_reference(self.receipt('Счёт № СЧ-2026-000001'), [self.row],[2])
        self.assertIsNone(row); self.assertEqual(reason,'invoice_contract_conflict')

    def test_cancelled_invoice_requires_review(self):
        row,reason=select_invoice_reference(self.receipt('Счёт № СЧ-2026-000001'), [{**self.row,'status':'cancelled'}])
        self.assertIsNone(row); self.assertEqual(reason,'invoice_not_payable')

    def test_contract_only_payment_keeps_existing_matching(self):
        row,reason=select_invoice_reference(self.receipt('Оплата по договору № SYN-1'), [self.row],[1])
        self.assertIsNone(row); self.assertIsNone(reason)

    def test_invoice_number_boundaries(self):
        row,reason=select_invoice_reference(self.receipt('Счёт № СЧ-2026-0000019'), [self.row])
        self.assertIsNone(row); self.assertEqual(reason,'invoice_not_found')


class InvoicePdfTests(unittest.TestCase):
    def test_libreoffice_conversion_when_available(self):
        import os
        import shutil
        from src.integrations.invoices import generate_invoice_files
        executable=os.environ.get('TEST_LIBREOFFICE_PATH') or shutil.which('soffice') or shutil.which('libreoffice')
        if not executable:
            windows=Path('C:/Program Files/LibreOffice/program/soffice.exe')
            executable=str(windows) if windows.is_file() else None
        if not executable: self.skipTest('LibreOffice is not installed; actual PDF conversion requires it')
        snapshot=build_invoice_snapshot(**data());snapshot['number']='СЧ-2026-000001'
        with TemporaryDirectory() as directory:
            word,pdf=generate_invoice_files(snapshot,Path(directory),libreoffice_path=executable)
            self.assertTrue(word.is_file())
            self.assertTrue(pdf.read_bytes().startswith(b'%PDF-'))
