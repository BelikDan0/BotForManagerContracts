from copy import deepcopy
from datetime import date,timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.bank_simulation import business_today
from src.integrations.closing_documents import (ClosingInputError,build_closing_snapshot,closing_date,closing_lines,
    closing_periods,closing_signature,generate_closing_files,render_closing_docx,template_identity,template_values)


def inputs():
    end=business_today()-timedelta(days=1);start=end-timedelta(days=29)
    contract=Obj(id=1,contract_number='SYN-CLOSE-1',version=1,agreement_date=start,start_date=start,end_date=end,
                 subject='Синтетические услуги <тест> & проверка',currency='RUB')
    stages=[Obj(id=1,period_start=start,period_end=end,amount_due=Decimal('30000'),amount_paid=Decimal('20000'),currency='RUB'),
            Obj(id=2,period_start=start,period_end=end,amount_due=Decimal('30000'),amount_paid=Decimal('0'),currency='RUB')]
    customer=Obj(legal_entity_name='Синтетический заказчик',inn='0123456789',kpp='012345678',ogrn='',address='Тест 1',
                 signer_name='Синтетический подписант 1',signer_position='Директор')
    executor=Obj(name='Синтетический исполнитель',inn='0123456780',kpp='012345678',ogrn='',address='Тест 2',
                 signer_name='Синтетический подписант 2',signer_position='Директор')
    return contract,stages,customer,executor


def snapshot(kind='act',**changes):
    contract,stages,customer,executor=inputs()
    kwargs=dict(contract=contract,customer=customer,executor=executor,period=closing_periods(contract,stages)[0],
                kind=kind,event='period_closed',document_date=business_today(),tax='none')
    kwargs.update(changes)
    return build_closing_snapshot(**kwargs)


class ClosingRulesTests(unittest.TestCase):
    def test_advance_and_balance_form_one_full_service_period(self):
        contract,stages,_,_=inputs();groups=closing_periods(contract,stages)
        self.assertEqual(len(groups),1);self.assertEqual(groups[0].amount,Decimal('60000'))
        self.assertEqual(groups[0].obligation_ids,(1,2))

    def test_payment_does_not_change_closing_amount_or_preview_signature(self):
        contract,stages,customer,executor=inputs()
        first=build_closing_snapshot(contract=contract,customer=customer,executor=executor,
            period=closing_periods(contract,stages)[0],kind='act',event='period_closed',document_date=business_today(),tax='none')
        for stage in stages:stage.amount_paid=stage.amount_due
        second=build_closing_snapshot(contract=contract,customer=customer,executor=executor,
            period=closing_periods(contract,stages)[0],kind='act',event='period_closed',document_date=business_today(),tax='none')
        self.assertEqual(first['amount'],'60000.00')
        self.assertEqual(closing_signature(first),closing_signature(second))

    def test_different_service_periods_stay_separate(self):
        contract,stages,_,_=inputs();middle=contract.start_date+timedelta(days=14)
        stages[0].period_end=middle;stages[1].period_start=middle+timedelta(days=1)
        self.assertEqual(len(closing_periods(contract,stages)),2)

    def test_overlapping_periods_are_not_double_closed(self):
        contract,stages,_,_=inputs();stages[1].period_start=contract.start_date+timedelta(days=1)
        with self.assertRaises(ClosingInputError):closing_periods(contract,stages)

    def test_unknown_period_requires_source_data(self):
        contract,stages,_,_=inputs();contract.start_date=None;stages[0].period_start=None
        with self.assertRaises(ClosingInputError):closing_periods(contract,stages)

    def test_contract_period_fallback_is_explicit(self):
        contract,stages,_,_=inputs()
        for stage in stages:stage.period_start=stage.period_end=None
        group=closing_periods(contract,stages)[0]
        self.assertEqual(group.start,contract.start_date);self.assertEqual(group.end,contract.end_date)

    def test_date_parser(self):
        self.assertEqual(closing_date('16.11.2026'),date(2026,11,16))
        self.assertEqual(closing_date('2026-11-16'),date(2026,11,16))
        with self.assertRaises(ClosingInputError):closing_date('31.02.2026')

    def test_future_document_date_rejected(self):
        with self.assertRaises(ClosingInputError):snapshot(document_date=business_today()+timedelta(days=1))

    def test_date_before_service_start_rejected(self):
        contract,_,_,_=inputs()
        with self.assertRaises(ClosingInputError):snapshot(document_date=contract.start_date-timedelta(days=1))

    def test_period_closed_cannot_be_declared_early(self):
        contract,_,_,_=inputs()
        with self.assertRaises(ClosingInputError):snapshot(document_date=contract.start_date,event='period_closed')

    def test_early_work_completion_is_explicit(self):
        contract,_,_,_=inputs();result=snapshot(document_date=contract.start_date,event='work_completed')
        self.assertTrue(result['early_completion'])
        self.assertIn('Досрочное', '\n'.join(closing_lines(result)))

    def test_vat_is_included_in_service_value(self):
        result=snapshot(tax='inc20_00')
        self.assertEqual(result['amount'],'60000.00')
        self.assertEqual(result['tax']['amount'],'10000.00')
        self.assertEqual(result['net_amount'],'50000.00')

    def test_upd_is_status_two_and_demo_form_is_marked(self):
        result=snapshot('upd');text='\n'.join(closing_lines(result))
        self.assertEqual(result['upd_status'],'2')
        self.assertIn('ДЕМОНСТРАЦИОННАЯ',text)
        self.assertIn('Не является счётом-фактурой',text)

    def test_unsupported_type_or_basis_rejected(self):
        for changes in ({'kind':'invoice'},{'event':'payment_received'}):
            with self.assertRaises(ClosingInputError):snapshot(**changes)

    def test_missing_requisites_not_invented(self):
        _,_,customer,_=inputs();customer.signer_name=''
        with self.assertRaisesRegex(ClosingInputError,'подписант'):snapshot(customer=customer)

    def test_currency_not_converted(self):
        contract,stages,_,_=inputs();stages[0].currency='USD'
        with self.assertRaises(ClosingInputError):closing_periods(contract,stages)

    def test_services_detailed_only_when_saved_totals_agree(self):
        services=[{'name':'Синтетическая услуга 1','amount':'40000'},{'name':'Синтетическая услуга 2','amount':'20000'}]
        self.assertEqual(len(snapshot(services=services)['items']),2)
        result=snapshot(services=[{'name':'Нельзя выдумывать долю','amount':'1'}])
        self.assertEqual(len(result['items']),1)
        self.assertEqual(result['items'][0]['amount'],'60000.00')

    def test_snapshot_is_json_safe_and_detached(self):
        result=snapshot();self.assertEqual(json.loads(json.dumps(result)),result)
        changed=deepcopy(result);changed['executor']['address']='Изменённый адрес'
        self.assertNotEqual(closing_signature(result),closing_signature(changed))

    def test_both_forms_are_valid_docx_and_do_not_forge_signatures(self):
        with TemporaryDirectory() as folder:
            for kind in ('act','upd'):
                result=snapshot(kind);result['number']='SYN-1'
                path=render_closing_docx(result,Path(folder)/(kind+'.docx'))
                with ZipFile(path) as archive:
                    self.assertIsNone(archive.testzip())
                    root=ET.fromstring(archive.read('word/document.xml'))
                    text=' '.join(t.text or '' for t in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t'))
                self.assertIn('60000.00',text)
                self.assertIn(result['items'][0]['name'],text)
                self.assertIn('Подпись: ______________',text)
                self.assertIn('Создание формы не подтверждает наличие подписей',text)

    def test_approved_template_values_have_facts_and_both_parties(self):
        result=snapshot('upd');result['number']='SYN-1';values=template_values(result)
        self.assertEqual(values['closing.upd_status'],'2')
        self.assertEqual(values['closing.total_amount'],'60000.00')
        self.assertEqual(values['client.inn'],'0123456789')
        self.assertEqual(values['executor.inn'],'0123456780')

    def test_template_changes_invalidate_identity(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'act.docx';path.write_bytes(b'synthetic-template-one')
            first=template_identity(path,'act');path.write_bytes(b'synthetic-template-two')
            self.assertNotEqual(first,template_identity(path,'act'))
        with self.assertRaises(ClosingInputError):template_identity(Path('/tmp/nonexistent-closing-template.docx'),'act')


class ClosingPdfTests(unittest.TestCase):
    def test_actual_libreoffice_when_available(self):
        import os,shutil
        executable=os.environ.get('TEST_LIBREOFFICE_PATH') or shutil.which('soffice') or shutil.which('libreoffice')
        if not executable:
            candidate=Path('C:/Program Files/LibreOffice/program/soffice.exe')
            executable=str(candidate) if candidate.is_file() else None
        if not executable:self.skipTest('LibreOffice not installed')
        with TemporaryDirectory() as folder:
            for kind in ('act','upd'):
                result=snapshot(kind);result['number']='SYN-1'
                _,pdf=generate_closing_files(result,Path(folder)/kind,libreoffice_path=executable)
                self.assertTrue(pdf.read_bytes().startswith(b'%PDF-'))


class ClosingTemplateTests(unittest.TestCase):
    def test_unrelated_document_is_not_silently_accepted_as_template(self):
        from src.integrations.closing_documents import validate_closing_template
        with TemporaryDirectory() as folder:
            result=snapshot();result['number']='SYN-1'
            path=render_closing_docx(result,Path(folder)/'unrelated.docx')
            with self.assertRaisesRegex(ClosingInputError,'не хватает полей'):validate_closing_template(path)

    def test_placeholder_template_validates_and_renders_with_saved_facts(self):
        from src.integrations.closing_documents import validate_closing_template
        from src.integrations.docx_template import render_docx_package
        with TemporaryDirectory() as folder:
            result=snapshot('upd');result['number']='SYN-1'
            template=Path(folder)/'template.docx';render_closing_docx(result,template)
            with ZipFile(template) as source:
                entries={name:source.read(name) for name in source.namelist()}
            W='http://schemas.openxmlformats.org/wordprocessingml/2006/main'
            root=ET.fromstring(entries['word/document.xml']);body=root.find(f'{{{W}}}body')
            fields=['closing.number','closing.date','closing.total_amount','closing.period_start','closing.period_end',
                    'client.name','executor.name','closing.services','closing.upd_status']
            for field in fields:
                paragraph=ET.Element(f'{{{W}}}p');body.insert(max(0,len(body)-1),paragraph);run=ET.SubElement(paragraph,f'{{{W}}}r')
                ET.SubElement(run,f'{{{W}}}t').text='{{ '+field+' }}'
            entries['word/document.xml']=ET.tostring(root)
            with ZipFile(template,'w') as archive:
                for name,content in entries.items():archive.writestr(name,content)
            validate_closing_template(template)
            output=Path(folder)/'rendered.docx';render_docx_package(template,output,template_values(result))
            with ZipFile(output) as archive:
                xml=archive.read('word/document.xml').decode()
            self.assertNotIn('{{',xml)
            self.assertIn('60000.00',xml)
