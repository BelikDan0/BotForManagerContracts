"""Synthetic Russian bank statements: strict parsing and stable operation identities."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
import csv
import importlib.util
import unittest
from zipfile import ZipFile

from src.integrations.statement_file import (MAX_BYTES, StatementFileError, parse_statement)

OWN='40702810000000000001'
OTHER_OWN='40702810000000000002'
PAYER='40702810000000000003'
TODAY=date(2026,11,19)


def document(**changes):
    values={'СекцияДокумент':'Платежное поручение','Номер':'00042','Дата':'18.11.2026','Сумма':'1000.25',
        'ПлательщикСчет':PAYER,'ПлательщикИНН':'0123456789','Плательщик1':'Synthetic payer',
        'ПолучательСчет':OWN,'ПолучательИНН':'0123456780','Получатель1':'Synthetic agency',
        'ДатаПоступило':'19.11.2026','ДатаСписано':'','НазначениеПлатежа':'Оплата по договору SYN-1'}
    values.update(changes)
    return '\n'.join(f'{k}={v}' for k,v in values.items())+'\nКонецДокумента'


def file_1c(documents=None,*,encoding='utf-8',balance=False):
    docs=[document()] if documents is None else documents
    header=f'1CClientBankExchange\nВерсияФормата=1.02\nКодировка={"DOS" if encoding=="cp866" else "Windows"}\nДатаНачала=18.11.2026\nДатаКонца=19.11.2026\nРасчСчет={OWN}\n'
    if balance:
        header+=f'СекцияРасчСчет\nДатаНачала=18.11.2026\nДатаКонца=19.11.2026\nРасчСчет={OWN}\nНачальныйОстаток=0.00\nВсегоПоступило=1000.25\nВсегоСписано=0.00\nКонечныйОстаток=1000.25\nКонецРасчСчет\n'
    return (header+'\n'.join(docs)+'\nКонецФайла').encode(encoding)


HEADERS=['document_type','document_number','document_date','booking_date','amount','currency','payer_account','payer_inn','payer_name','payee_account','payee_inn','payee_name','purpose','operation_id']


def csv_rows(rows=None,*,delimiter=';',encoding='utf-8-sig'):
    row=['Платежное поручение','42','18.11.2026','19.11.2026','1000,25','RUB',PAYER,'0123456789',
        'Synthetic payer',OWN,'0123456780','Synthetic agency','Оплата по договору SYN-1','']
    stream=StringIO();writer=csv.writer(stream,delimiter=delimiter);writer.writerow(HEADERS)
    writer.writerows([row] if rows is None else rows)
    return stream.getvalue().encode(encoding)


class StatementFileTests(unittest.TestCase):
    def parse(self,content=None,name='statement.txt',**kwargs):
        return parse_statement(content or file_1c(),name,OWN,today=TODAY,**kwargs)

    def test_real_1c_structure_and_execution_date_in_three_encodings(self):
        for encoding in ('utf-8','utf-8-sig','cp1251','cp866'):
            result=self.parse(file_1c(encoding=encoding,balance=True))
            entry=result.entries[0]
            self.assertEqual(entry.amount,'1000.25');self.assertEqual(entry.booking_date,'2026-11-19')
            self.assertEqual(entry.document_date,'2026-11-18');self.assertEqual(entry.document_number,'42')
            self.assertEqual(entry.direction,'credit');self.assertEqual(result.balances_checked,1)

    def test_one_c_and_csv_have_the_same_identity_and_financial_fingerprint(self):
        one=self.parse().entries[0]
        for delimiter in (';',',','\t'):
            two=self.parse(csv_rows(delimiter=delimiter),name='statement.csv').entries[0]
            self.assertEqual(one.operation_id,two.operation_id)
            self.assertEqual(one.fingerprint,two.fingerprint)

    def test_filename_row_order_and_export_generation_time_do_not_change_identity(self):
        first=self.parse().entries[0]
        content=file_1c([document(Номер='43'),document()]).replace(b'1CClientBankExchange\n',
            '1CClientBankExchange\nДатаСоздания=19.11.2026\nВремяСоздания=12:34:56\n'.encode())
        second=self.parse(content,name='renamed.txt').entries[1]
        self.assertEqual(first.operation_id,second.operation_id)

    def test_amount_and_purpose_changes_conflict_under_the_same_document_key(self):
        original=self.parse().entries[0]
        changed=self.parse(file_1c([document(Сумма='1000.26')])).entries[0]
        self.assertEqual(original.operation_id,changed.operation_id)
        self.assertNotEqual(original.fingerprint,changed.fingerprint)
        with self.assertRaises(StatementFileError):self.parse(file_1c([document(),document(Сумма='1000.26')]))

    def test_true_duplicate_rows_are_collapsed_before_balance_validation(self):
        result=self.parse(file_1c([document(),document()],balance=True))
        self.assertEqual(len(result.entries),1);self.assertEqual(result.duplicate_rows,1)

    def test_same_native_id_cannot_refer_to_different_documents(self):
        with self.assertRaises(StatementFileError):
            self.parse(file_1c([document(ИдентификаторОперации='BANK-1'),document(Номер='43',ИдентификаторОперации='BANK-1')]))
        with self.assertRaises(StatementFileError):
            self.parse(file_1c([document(),document(ИдентификаторОперации='BANK-1'),document(Номер='43',ИдентификаторОперации='BANK-1')]))

    def test_different_native_ids_on_an_indistinguishable_document_are_not_silently_merged(self):
        with self.assertRaises(StatementFileError):
            self.parse(file_1c([document(ИдентификаторОперации='BANK-1'),document(ИдентификаторОперации='BANK-2')]))

    def test_unexecuted_payment_orders_are_not_incoming_money(self):
        result=self.parse(file_1c([document(ДатаПоступило='',ДатаСписано='')]))
        self.assertEqual(result.entries,());self.assertEqual(result.unexecuted_rows,1)

    def test_1c_empty_markers_and_multiline_purpose(self):
        row=document(НазначениеПлатежа='',НазначениеПлатежа1='Оплата по договору',НазначениеПлатежа2='SYN-1')
        self.assertEqual(self.parse(file_1c([row])).entries[0].purpose,'Оплата по договору SYN-1')
        with self.assertRaises(StatementFileError):
            self.parse(file_1c([document(НазначениеПлатежа1='Другое назначение')]))

    def test_debits_and_own_account_transfers_are_classified_without_creating_receipts(self):
        out=document(ПлательщикСчет=OWN,ПолучательСчет=PAYER,ПлательщикИНН='0123456780',ПолучательИНН='0123456789',
            ДатаПоступило='',ДатаСписано='19.11.2026')
        entry=self.parse(file_1c([out])).entries[0]
        self.assertEqual(entry.direction,'debit');self.assertFalse(entry.internal)
        internal=document(ПлательщикСчет=OTHER_OWN)
        self.assertTrue(self.parse(file_1c([internal]),owned_accounts=[OTHER_OWN]).entries[0].internal)

    def test_payment_order_spelling_and_ruble_currency_aliases_do_not_create_new_keys(self):
        base=self.parse().entries[0]
        for doc_type,currency in [('Платёжное поручение','RUR'),('ПЛАТЕЖНОЕ ПОРУЧЕНИЕ','643'),('payment_order','810')]:
            values=document(Валюта=currency).replace('СекцияДокумент=Платежное поручение','СекцияДокумент='+doc_type)
            other=self.parse(file_1c([values])).entries[0]
            self.assertEqual(base.operation_id,other.operation_id)
            self.assertEqual(base.fingerprint,other.fingerprint)

    def test_unknown_taxpayer_or_empty_purpose_is_retained_for_manual_review(self):
        entry=self.parse(file_1c([document(ПлательщикИНН='0',НазначениеПлатежа='')])).entries[0]
        self.assertIsNone(entry.payer_inn);self.assertEqual(entry.purpose,'')
        with self.assertRaises(StatementFileError):self.parse(file_1c([document(ПлательщикИНН='123')]))

    def test_unknown_currency_future_dates_and_period_mismatch_stop_the_entire_file(self):
        for row in (document(Валюта='USD'),document(ДатаПоступило='20.11.2026'),document(Дата='20.11.2026'),document(ДатаПоступило='17.11.2026',Дата='17.11.2026')):
            with self.assertRaises(StatementFileError):self.parse(file_1c([row]))
        with self.assertRaises(StatementFileError):
            parse_statement(file_1c(),'file.txt','40702840000000000001',today=TODAY)

    def test_incomplete_file_or_nested_sections_are_rejected(self):
        for content in (file_1c()[:-len('КонецФайла'.encode())],file_1c().replace('КонецДокумента'.encode(),b''),
                        file_1c().replace('КонецДокумента'.encode(),'СекцияДокумент=Платежное поручение'.encode())):
            with self.assertRaises(StatementFileError):self.parse(content)

    def test_bank_balance_and_turnover_mismatch_rejects_partial_or_modified_files(self):
        for content in (file_1c(balance=True).replace(b'1000.25',b'1001.25',1),
                        file_1c([document(Сумма='999.00')],balance=True)):
            with self.assertRaises(StatementFileError):self.parse(content)

    def test_wrong_selected_account_is_not_imported(self):
        content=file_1c().replace(OWN.encode(),OTHER_OWN.encode())
        with self.assertRaises(StatementFileError):self.parse(content)

    def test_account_sections_without_operations_can_confirm_a_zero_turnover_statement(self):
        content=file_1c([],balance=True).replace(b'1000.25',b'0.00')
        result=self.parse(content)
        self.assertEqual(result.entries,());self.assertEqual(result.balances_checked,1)

    def test_csv_missing_or_duplicate_headers_do_not_guess_bank_layout(self):
        for content in (b'date;amount\n2026-11-19;1000',csv_rows().replace(b'document_type;',b'amount;',1)):
            with self.assertRaises(StatementFileError):self.parse(content,name='file.csv')

    def test_csv_encoding_and_quoted_multiline_purpose(self):
        from src.integrations.statement_file import table_rows
        row=table_rows(csv_rows(),'.csv')[1]
        row[12]='Оплата по договору\nSYN-1'
        content=csv_rows([row],encoding='cp1251')
        entry=self.parse(content,name='file.csv').entries[0]
        self.assertEqual(entry.amount,'1000.25')
        self.assertEqual(entry.purpose,'Оплата по договору SYN-1')

    def test_excel_numeric_account_cannot_be_recovered_by_guessing(self):
        from src.integrations.statement_file import account,inn
        with self.assertRaises(StatementFileError):account(int(OWN))
        with self.assertRaises(StatementFileError):inn(1234567890)

    def test_bad_size_pdf_and_corrupt_xlsx_are_rejected(self):
        for content,name in ((b'%PDF-no','file.pdf'),(b'wrong','file.xlsx'),(b'x'*(MAX_BYTES+1),'file.txt')):
            with self.assertRaises(StatementFileError):self.parse(content,name=name)
        with self.assertRaises(StatementFileError):
            parse_statement(b'','file.txt',OWN,today=TODAY)


@unittest.skipUnless(importlib.util.find_spec('openpyxl'),'openpyxl is required for XLSX checks')
class StatementXlsxTests(unittest.TestCase):
    def workbook(self,*,formula=False,numeric=False):
        from openpyxl import Workbook
        book=Workbook();sheet=book.active;sheet.append(HEADERS)
        from src.integrations.statement_file import table_rows
        row=table_rows(csv_rows(),'.csv')[1]
        if formula:row[4]='=1+1'
        if numeric:row[6]=int(PAYER)
        sheet.append(row);target=BytesIO();book.save(target);book.close();return target.getvalue()

    def test_xlsx_and_txt_have_identical_normalized_identity(self):
        txt=parse_statement(file_1c(),'file.txt',OWN,today=TODAY).entries[0]
        excel=parse_statement(self.workbook(),'file.xlsx',OWN,today=TODAY).entries[0]
        self.assertEqual(txt.operation_id,excel.operation_id);self.assertEqual(txt.fingerprint,excel.fingerprint)

    def test_formula_and_numeric_account_are_rejected(self):
        for kwargs in ({'formula':True},{'numeric':True}):
            with self.assertRaises(StatementFileError):parse_statement(self.workbook(**kwargs),'file.xlsx',OWN,today=TODAY)
