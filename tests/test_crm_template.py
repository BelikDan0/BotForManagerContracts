from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.contract_templates import (
    detect_template_profile, money_in_russian, russian_date, template_path,
    terms_example, validate_template_terms,
)
from src.integrations.contract_terms import ContractInputError, parse_contract_terms
from src.integrations.crm_templates import CrmDetails, parse_crm_details
from src.integrations.docx_template import PLACEHOLDER, render_docx_package
from src.integrations.template_import import NS, paragraph_text
from tests.test_seo_template import synthetic_card


def root(path):
    with ZipFile(path) as archive:
        return ET.fromstring(archive.read('word/document.xml'))


def text(path):
    return '\n'.join(paragraph_text(p) for p in root(path).findall('.//w:p', NS))


def details():
    return CrmDetails('г. Учебный город', 'директора Заказчика А.А., действующего на основании Устава',
                      'директора Исполнителя Б.Б., действующего на основании Устава', 'Арбитражном суде Учебного края')


def values(customer_ip=False, executor_ip=False):
    customer = synthetic_card('Учебный заказчик', ip=customer_ip)
    executor = synthetic_card('Учебный исполнитель', ip=executor_ip)
    customer['signer_name'] = 'Заказчиков А.А.'
    executor.update(signer_name='Исполнителев Б.Б.', inn='001234568001' if executor_ip else '0012345680', ogrn='313000000004102' if executor_ip else '1130000000108')
    data = replace(details(), customer_representative='лично' if customer_ip else details().customer_representative,
                   executor_representative='лично' if executor_ip else details().executor_representative)
    terms = parse_contract_terms(terms_example('crm'))
    result = data.values() | data.party_values(customer, executor)
    result.update({'contract.number': 'CRM-TEST-12', 'contract.date_long': russian_date(terms.agreement_date),
                   'contract.start_date_long': russian_date(terms.start_date), 'contract.end_date_long': russian_date(terms.end_date),
                   'contract.amount_full': money_in_russian(terms.amount), 'contract.amount_numeric': '55 000,00 ₽'})
    for prefix, card in (('client', customer), ('executor', executor)):
        result.update({prefix + '.' + ('name' if key == 'legal_entity_name' else key): value for key, value in card.items()})
    return result


class CrmTemplateTests(unittest.TestCase):
    def test_crm_price_payment_and_period_are_independent_of_seo(self):
        terms = parse_contract_terms(terms_example('crm'))
        self.assertEqual(terms.amount, Decimal('55000.00'))
        validate_template_terms('crm', terms)
        # CRM has explicit dates, not SEO/GEO's fixed 30-day reporting period.
        validate_template_terms('crm', replace(terms, end_date=terms.end_date.replace(day=15)))
        validate_template_terms('crm', replace(terms, amount=Decimal('72500.25')))
        for changed in (replace(terms, services='SEO'), replace(terms, billing_type='one_time'),
                        replace(terms, payment_terms='По пункту 5.2 шаблона SEO')):
            with self.assertRaises(ContractInputError):
                validate_template_terms('crm', changed)

    def test_details_normalize_city_and_reject_empty_duplicate_or_example_data(self):
        sample = ('Город: г. Учебный город\nПредставитель заказчика: лично\n'
                  'Представитель исполнителя: директора А.А., действующего на основании Устава\n'
                  'Суд: Арбитражном суде Учебного края')
        self.assertEqual(parse_crm_details(sample).city, 'Учебный город')
        for invalid in (sample + '\nГород: Иной', sample.replace('Суд:', 'Район:'), sample.replace('лично', '{{ client.inn }}')):
            with self.assertRaises(ContractInputError):
                parse_crm_details(invalid)
        with self.assertRaises(ContractInputError):
            replace(details(), city='г.')
        with self.assertRaises(ContractInputError):
            replace(details(), court='укажите суд')
        with self.assertRaises(ContractInputError):
            replace(details(), executor_representative='')

    def test_observed_court_city_typo_is_corrected_without_guessing_other_names(self):
        self.assertEqual(replace(details(), court="Арбитражном суде города Краснодар").court,
                         "Арбитражном суде города Краснодара")
        self.assertEqual(replace(details(), court="Арбитражном суде города Краснодара").court,
                         "Арбитражном суде города Краснодара")
        self.assertEqual(replace(details(), court="Арбитражном суде города Москвы").court,
                         "Арбитражном суде города Москвы")

    def test_configured_renamed_crm_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            configured = Path(directory) / 'custom.docx'
            shutil.copyfile(template_path('crm'), configured)
            self.assertEqual(detect_template_profile(configured), 'crm')

    def test_all_party_combinations_fill_main_agreement_and_annex(self):
        for customer_ip in (False, True):
            for executor_ip in (False, True):
                with self.subTest(customer_ip=customer_ip, executor_ip=executor_ip), tempfile.TemporaryDirectory() as directory:
                    output = Path(directory) / 'result.docx'
                    data = values(customer_ip, executor_ip)
                    render_docx_package(template_path('crm'), output, data)
                    rendered = text(output)
                    self.assertNotIn('{{', rendered)
                    self.assertEqual(rendered.count('CRM-TEST-12'), 2)
                    self.assertEqual(rendered.count(data['contract.date_long']), 2)
                    self.assertEqual(rendered.count(data['contract.start_date_long']), 2)
                    self.assertEqual(rendered.count(data['contract.end_date_long']), 2)
                    self.assertEqual(rendered.count(data['contract.amount_full']), 1)
                    self.assertEqual(rendered.count('55 000,00 ₽'), 1)
                    for prefix in ('client', 'executor'):
                        self.assertIn(data['crm.' + prefix + '_preamble'], rendered)
                        self.assertEqual(rendered.count(data[prefix + '.signer_name']), 2)
                        self.assertEqual(rendered.count(data['crm.' + prefix + '_inn_details']), 2)
                    self.assertIn('100% предоплаты в течение 3 (трех) рабочих дней', rendered)
                    self.assertIn('продлен только путем заключения дополнительного соглашения', rendered)
                    self.assertIn('Создание медиаплана ( до 8 креативов в месяц)', rendered)
                    self.assertIn('в сфере общественного питания', rendered)
                    self.assertIn('Арбитражном суде Учебного края', rendered)
                    self.assertNotIn('автоматически пролонгируется', rendered)
                    tables = root(output).findall('.//w:tbl', NS)
                    self.assertEqual(len(tables), 3)
                    self.assertEqual(len(tables[1].findall('w:tr', NS)), 8)
                    if customer_ip and executor_ip:
                        self.assertNotIn('КПП', rendered)

    def test_template_contains_no_fixed_price_identifiers_or_source_metadata(self):
        source = template_path('crm')
        rendered = text(source)
        for marker in ('55 000', '26-10/09', 'Южноморск', 'Кузнецова', 'Лебедев', 'Эталон Маркетинг', '@'):
            self.assertNotIn(marker, rendered)
        self.assertIsNone(re.search(r'\b\d{10,20}\b', rendered))
        with ZipFile(source) as archive:
            self.assertEqual(len(ET.fromstring(archive.read('docProps/core.xml'))), 0)

    def test_missing_data_prevents_partial_output(self):
        with tempfile.TemporaryDirectory() as directory:
            data = values()
            data['crm.client_preamble'] = ''
            output = Path(directory) / 'result.docx'
            with self.assertRaises(ContractInputError):
                render_docx_package(template_path('crm'), output, data)
            self.assertFalse(output.exists())

    def test_changed_amount_replaces_both_price_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            data = values()
            data.update({'contract.amount_full': money_in_russian(Decimal('72500.25')), 'contract.amount_numeric': '72 500,25 ₽'})
            output = Path(directory) / 'result.docx'
            render_docx_package(template_path('crm'), output, data)
            rendered = text(output)
            self.assertIn(data['contract.amount_full'], rendered)
            self.assertIn('72 500,25 ₽', rendered)
            self.assertNotIn('55 000', rendered)
