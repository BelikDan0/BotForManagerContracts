from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.contract_templates import (
    detect_template_profile, russian_date, template_path, terms_example, validate_template_terms, validate_seo_card,
)
from src.integrations.contract_terms import ContractInputError, parse_contract_terms
from src.integrations.direct_templates import DirectDetails, parse_direct_details, DIRECT_PAYMENT_TERMS
from src.integrations.docx_template import render_docx_package
from src.integrations.template_import import NS, paragraph_text
from tests.test_seo_template import synthetic_card


def root(path):
    with ZipFile(path) as archive:
        return ET.fromstring(archive.read('word/document.xml'))


def text(path):
    return '\n'.join(paragraph_text(p) for p in root(path).findall('.//w:p', NS))


def details():
    return DirectDetails('г. Учебный город', 'Учебный регион', 'https://direct.test', 'Учебный город, ул. Учебная, д. 3',
                         'директора Заказчика А.А., действующего на основании Устава',
                         'директора Исполнителя Б.Б., действующего на основании Устава', '50000.00', '25000.00', '70000.00')


def values(customer_ip=False, executor_ip=False, data=None):
    data = data or details()
    data = replace(data, customer_representative='лично' if customer_ip else data.customer_representative,
                   executor_representative='лично' if executor_ip else data.executor_representative)
    customer = synthetic_card('Учебный заказчик', ip=customer_ip)
    executor = synthetic_card('Учебный исполнитель', ip=executor_ip)
    executor.update(inn='001234568001' if executor_ip else '0012345680', ogrn='313000000004102' if executor_ip else '1130000000108')
    customer['signer_name'], executor['signer_name'] = 'Заказчиков А.А.', 'Исполнителев Б.Б.'
    terms = replace(parse_contract_terms(terms_example('direct')), amount=data.initial_total)
    data.validate_total(terms)
    result = data.values() | data.party_values(customer, executor)
    result.update({'contract.number': 'DIRECT-TEST-73', 'contract.date_long': russian_date(terms.agreement_date)})
    for prefix, card in (('client', customer), ('executor', executor)):
        result.update({prefix + '.' + ('name' if key == 'legal_entity_name' else key): value for key, value in card.items()})
    return result


class DirectTemplateTests(unittest.TestCase):
    def test_initial_recurring_and_ai_prices_and_total(self):
        data = details()
        terms = parse_contract_terms(terms_example('direct'))
        self.assertEqual(terms.amount, Decimal('120000.00'))
        validate_template_terms('direct', terms)
        data.validate_total(terms)
        self.assertEqual(data.initial_total, Decimal('120000.00'))
        self.assertEqual(data.pricing_snapshot()['recurring_amount'], '25000.00')
        self.assertTrue(data.pricing_snapshot()['ai_one_time'])
        self.assertTrue(data.pricing_snapshot()['ai_separate_invoice'])
        self.assertFalse(data.pricing_snapshot()['advertising_budget_included'])
        with self.assertRaises(ContractInputError):
            data.validate_total(replace(terms, amount=Decimal('145000.00')))
        for invalid in (replace(terms, services='SEO'), replace(terms, billing_type='one_time'),
                        replace(terms, end_date=terms.end_date.replace(day=31)),
                        replace(terms, payment_terms='По разделу 6 шаблона CRM')):
            with self.assertRaises(ContractInputError):
                validate_template_terms('direct', invalid)

    def test_details_parse_money_and_bare_domain_without_inventing_other_data(self):
        sample = ('Город: г. Учебный город\nРегион: Учебный регион\nСайт: direct.test\nАдрес объекта: Учебный адрес\n'
                  'Представитель заказчика: лично\nПредставитель исполнителя: лично\n'
                  'Первый период Директа: 50000,50\nСледующие периоды Директа: 25000\nИИ-модуль: 70000.25')
        parsed = parse_direct_details(sample)
        self.assertEqual(parsed.city, 'Учебный город')
        self.assertEqual(parsed.site, 'https://direct.test')
        self.assertEqual(parsed.initial_total, Decimal('120000.75'))
        for invalid in (sample + '\nГород: Другой', sample.replace('Регион:', 'Область:'),
                        sample.replace('лично', '{{ client.inn }}'), sample.replace('direct.test', 'javascript:alert(1)')):
            with self.assertRaises(ContractInputError):
                parse_direct_details(invalid)
        for invalid in ('NaN', 'Infinity', '-1', '0', '1.001', '1e5', '10000000000000000'):
            with self.assertRaises(ContractInputError):
                replace(details(), setup_amount=invalid)

    def test_all_four_party_combinations_fill_both_sets_of_requisites(self):
        for customer_ip in (False, True):
            for executor_ip in (False, True):
                with self.subTest(customer_ip=customer_ip, executor_ip=executor_ip), tempfile.TemporaryDirectory() as directory:
                    result = values(customer_ip, executor_ip)
                    output = Path(directory) / 'direct.docx'
                    render_docx_package(template_path('direct'), output, result)
                    rendered = text(output)
                    self.assertNotIn('{{', rendered)
                    self.assertEqual(rendered.count('DIRECT-TEST-73'), 2)
                    self.assertEqual(rendered.count(result['contract.date_long']), 2)
                    for field in ('direct.setup_amount_full', 'direct.recurring_amount_full', 'direct.ai_amount_full', 'contract.amount_full'):
                        self.assertEqual(rendered.count(result[field]), 2)
                    for prefix in ('client', 'executor'):
                        self.assertIn(result['direct.' + prefix + '_preamble'], rendered)
                        self.assertEqual(rendered.count(result['direct.' + prefix + '_inn_details']), 2)
                        self.assertEqual(rendered.count(result[prefix + '.signer_name']), 2)
                    if customer_ip and executor_ip:
                        self.assertNotIn('КПП', rendered)
                    self.assertEqual(rendered.count('Учебный регион'), 3)
                    self.assertEqual(rendered.count('https://direct.test'), 2)
                    self.assertEqual(rendered.count(result['direct.object_address']), 2)
                    self.assertIn('5.2. ' + DIRECT_PAYMENT_TERMS, rendered)
                    for preserved in ('14 календарных дней', '30 календарных дней', 'оплачивается один раз по отдельному счету',
                                      'Рекламный бюджет в стоимость не входит', 'автоматически пролонгируется',
                                      'текст объемом 4–6 тысяч знаков', 'без ограничения'):
                        self.assertIn(preserved, rendered)
                    tables = root(output).findall('.//w:tbl', NS)
                    self.assertEqual([len(t.findall('w:tr', NS)) for t in tables], [1, 15, 1])
                    for table in (tables[0], tables[-1]):
                        self.assertIsNotNone(table.find('w:tr/w:trPr/w:cantSplit', NS))

    def test_changed_prices_replace_both_main_and_annex_values(self):
        with tempfile.TemporaryDirectory() as directory:
            data = replace(details(), setup_amount='45000.25', recurring_amount='22000.50', ai_amount='80000.00')
            result = values(data=data)
            output = Path(directory) / 'direct.docx'
            render_docx_package(template_path('direct'), output, result)
            rendered = text(output)
            for field in ('direct.setup_amount_full', 'direct.recurring_amount_full', 'direct.ai_amount_full', 'contract.amount_full'):
                self.assertEqual(rendered.count(result[field]), 2)
            for old in ('50 000 (', '25 000 (', '70 000 (', '120 000 ('):
                self.assertNotRegex(rendered, r'(?<![0-9])' + re.escape(old))

    def test_configured_copy_is_detected_and_missing_values_fail_before_output(self):
        with tempfile.TemporaryDirectory() as directory:
            configured = Path(directory) / 'custom.docx'
            configured.write_bytes(template_path('direct').read_bytes())
            self.assertEqual(detect_template_profile(configured), 'direct')
            result = values()
            del result['direct.ai_amount_full']
            output = Path(directory) / 'direct.docx'
            with self.assertRaises(ContractInputError):
                render_docx_package(configured, output, result)
            self.assertFalse(output.exists())

    def test_card_does_not_require_contacts_missing_from_source_form(self):
        card = synthetic_card('ИП Учебный', ip=True)
        del card['phone'], card['email']
        validate_seo_card(card, customer=True, label='Direct')
        with self.assertRaises(ContractInputError):
            validate_seo_card(dict(card, bank_name=''), customer=False, label='Direct')

    def test_asset_has_no_fixed_party_data_number_date_or_price(self):
        source = template_path('direct')
        rendered = text(source)
        for marker in ('ЯСНАЯ УЛЫБКА', 'Лебедев', 'Кравцова', 'Южноморск', 'Эталон Маркетинг', 'yasnaya-ulybka',
                       '26-11/04', '05.11.2026', 'Договору № 3', '50 000', '25 000', '70 000', '120 000'):
            self.assertNotIn(marker, rendered)
        self.assertIsNone(re.search(r'\b\d{10,20}\b', rendered))
        with ZipFile(source) as archive:
            self.assertEqual(len(ET.fromstring(archive.read('docProps/core.xml'))), 0)
