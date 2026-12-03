from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.contract_templates import detect_template_profile, russian_date, template_path, terms_example, validate_template_terms
from src.integrations.contract_terms import ContractInputError, parse_contract_terms
from src.integrations.docx_template import render_docx_package
from src.integrations.site_templates import SiteDetails, parse_site_details, site_payment_values
from src.integrations.template_import import NS, paragraph_text
from tests.test_seo_template import synthetic_card


def root(path):
    with ZipFile(path) as archive:
        return ET.fromstring(archive.read('word/document.xml'))


def text(path):
    return '\n'.join(paragraph_text(p) for p in root(path).findall('.//w:p', NS))


def details():
    return SiteDetails('г. Учебный город', 'https://site.test', 'сеть учебных пекарен', 'orders@site.test',
                       'директора Заказчика А.А., действующего на основании Устава',
                       'директора Исполнителя Б.Б., действующего на основании Устава',
                       'Арбитражный суд Учебного края', 'Налоговая формулировка подтверждена исполнителем.',
                       '06.12.2026', '15.12.2026', '29.12.2026')


def values(customer_ip=False, executor_ip=False, amount='95000.00'):
    terms = replace(parse_contract_terms(terms_example('site')), amount=Decimal(amount))
    data = replace(details(), customer_representative='лично' if customer_ip else details().customer_representative,
                   executor_representative='лично' if executor_ip else details().executor_representative)
    customer = synthetic_card('Учебный заказчик', ip=customer_ip)
    executor = synthetic_card('Учебный исполнитель', ip=executor_ip)
    customer['signer_name'], executor['signer_name'] = 'Заказчиков А.А.', 'Исполнителев Б.Б.'
    executor.update(inn='001234568001' if executor_ip else '0012345680', ogrn='313000000004102' if executor_ip else '1130000000108')
    result = data.values(terms) | data.party_values(customer, executor)
    result.update({'brand.name': 'Учебный бренд', 'contract.number': 'SITE-TEST-09',
                   'contract.date': terms.agreement_date.strftime('%d.%m.%Y'),
                   'contract.date_long': russian_date(terms.agreement_date),
                   'contract.end_date': terms.end_date.strftime('%d.%m.%Y')})
    for prefix, card in (('client', customer), ('executor', executor)):
        result.update({prefix + '.' + ('name' if key == 'legal_entity_name' else key): value for key, value in card.items()})
    return result


class SiteTemplateTests(unittest.TestCase):
    def test_price_is_95000_one_time_and_split_is_exact(self):
        terms = parse_contract_terms(terms_example('site'))
        self.assertEqual(terms.amount, Decimal('95000.00'))
        self.assertEqual(terms.billing_type, 'one_time')
        validate_template_terms('site', terms)
        payments = site_payment_values(terms)
        self.assertEqual(payments['site.advance_numeric'], '47 500,00 ₽')
        self.assertEqual(payments['site.balance_numeric'], '47 500,00 ₽')
        for invalid in (replace(terms, billing_type='monthly'), replace(terms, payment_terms='Аванс 100%'),
                        replace(terms, services='SEO'), replace(terms, amount=Decimal('95000.01'))):
            with self.assertRaises(ContractInputError):
                validate_template_terms('site', invalid)
        other = site_payment_values(replace(terms, amount=Decimal('100000.02')))
        self.assertEqual(other['site.advance_numeric'], '50 000,01 ₽')
        self.assertEqual(other['site.balance_numeric'], '50 000,01 ₽')

    def test_milestones_are_valid_dates_in_order_and_inside_terms(self):
        terms = parse_contract_terms(terms_example('site'))
        details().validate_terms(terms)
        for field, invalid in (('stage_1_end', '32.12.2026'), ('stage_2_end', '05.12.2026'), ('stage_3_end', '1.01.2027')):
            with self.assertRaises(ContractInputError):
                replace(details(), **{field: invalid})
        with self.assertRaises(ContractInputError):
            details().validate_terms(replace(terms, start_date=terms.start_date.replace(day=10)))
        with self.assertRaises(ContractInputError):
            details().validate_terms(replace(terms, end_date=terms.start_date.replace(day=20)))

    def test_details_parser_preserves_tax_and_does_not_use_requisites_email(self):
        sample = ('Город: г. Учебный город\nСайт: site.test\nСфера деятельности: учебное кафе\nEmail заявок: orders@site.test\n'
                  'Представитель заказчика: лично\nПредставитель исполнителя: лично\nСуд: Арбитражный суд Учебного края\n'
                  'Налогообложение: Налоговая формулировка из документов исполнителя\n'
                  'Этап 1 до: 06.12.2026\nЭтап 2 до: 15.12.2026\nЭтап 3 до: 29.12.2026')
        data = parse_site_details(sample)
        self.assertEqual(data.site, 'https://site.test')
        self.assertEqual(data.application_email, 'orders@site.test')
        self.assertEqual(data.city, 'Учебный город')
        for invalid in (sample + '\nГород: Другой', sample.replace('orders@site.test', 'invalid'),
                        sample.replace('site.test\nСфера', 'javascript:alert(1)\nСфера'),
                        sample.replace('лично', '{{ client.inn }}')):
            with self.assertRaises(ContractInputError):
                parse_site_details(invalid)

    def test_all_four_party_types_fill_agreement_and_annex(self):
        for customer_ip in (False, True):
            for executor_ip in (False, True):
                with self.subTest(customer_ip=customer_ip, executor_ip=executor_ip), tempfile.TemporaryDirectory() as directory:
                    result = values(customer_ip, executor_ip)
                    output = Path(directory) / 'site.docx'
                    render_docx_package(template_path('site'), output, result)
                    rendered = text(output)
                    self.assertNotIn('{{', rendered)
                    self.assertEqual(rendered.count('SITE-TEST-09'), 2)
                    self.assertIn(result['contract.date_long'], rendered)
                    self.assertIn('от ' + result['contract.date'], rendered)
                    self.assertEqual(rendered.count(result['site.site']), 2)
                    self.assertEqual(rendered.count('Учебный бренд'), 2)
                    self.assertEqual(rendered.count(result['site.activity']), 2)
                    self.assertIn('почту orders@site.test;', rendered)
                    self.assertIn('Налоговая формулировка подтверждена исполнителем.', rendered)
                    self.assertNotIn('упрощенной системы налогообложения', rendered)
                    self.assertNotIn('исполнителем..', rendered)
                    self.assertIn(result['contract.amount_full'], rendered)
                    self.assertIn(result['contract.amount_numeric'], rendered)
                    self.assertEqual(rendered.count(result['site.advance_full']), 2)
                    self.assertEqual(rendered.count(result['site.advance_numeric']), 2)
                    for key in ('site.stage_1_end', 'site.stage_2_end', 'site.stage_3_end', 'contract.end_date'):
                        self.assertIn('до ' + result[key], rendered)
                    for prefix in ('client', 'executor'):
                        self.assertIn(result['site.' + prefix + '_preamble'], rendered)
                        self.assertIn(result['site.' + prefix + '_inn_details'], rendered)
                        self.assertEqual(rendered.count(result[prefix + '.signer_name']), 2)
                    if customer_ip and executor_ip:
                        self.assertNotIn('КПП', rendered)
                    for retained in ('Каталог выпечки и хлеба', 'Корзина и оформление заказа', 'не менее 2 вариантов главной страницы',
                                     '2 круга правок', 'до 1 часа', '30 (тридцати) календарных дней', '3 (трех) рабочих дней'):
                        self.assertIn(retained, rendered)
                    tables = root(output).findall('.//w:tbl', NS)
                    self.assertEqual(len(tables), 2)
                    for table in tables:
                        self.assertIsNotNone(table.find('w:tr/w:trPr/w:cantSplit', NS))

    def test_changed_amount_updates_all_sums_and_snapshot_preserves_event_triggers(self):
        with tempfile.TemporaryDirectory() as directory:
            result = values(amount='100000.02')
            output = Path(directory) / 'site.docx'
            render_docx_package(template_path('site'), output, result)
            rendered = text(output)
            self.assertIn('100 000,02 ₽', rendered)
            self.assertEqual(rendered.count('50 000,01 ₽'), 2)
            self.assertEqual(rendered.count(result['site.advance_full']), 2)
            self.assertNotIn('47 500', rendered)
            self.assertNotIn('95 000', rendered)
        plan = details().payment_snapshot(parse_contract_terms(terms_example('site')))
        self.assertFalse(plan['recurring'])
        self.assertEqual(plan['advance_trigger'], 'agreement_signed')
        self.assertEqual(plan['balance_trigger'], 'acceptance_act_signed')
        self.assertEqual(plan['payment_due_workdays'], 3)
        self.assertEqual(plan['stage_4_end'], '2027-01-05')

    def test_renamed_copy_is_detected_and_missing_fields_create_no_output(self):
        with tempfile.TemporaryDirectory() as directory:
            configured = Path(directory) / 'custom.docx'
            configured.write_bytes(template_path('site').read_bytes())
            self.assertEqual(detect_template_profile(configured), 'site')
            output = Path(directory) / 'result.docx'
            result = values()
            del result['site.stage_2_end']
            with self.assertRaises(ContractInputError):
                render_docx_package(configured, output, result)
            self.assertFalse(output.exists())

    def test_asset_has_no_fixed_identifiers_prices_dates_or_metadata(self):
        source = template_path('site')
        rendered = text(source)
        for marker in ('Хлебный двор', 'Кузнецова', 'Лебедев', 'Южноморск', 'Эталон Маркетинг', 'hlebny-dvor',
                       '95000', '95 000', '47 500', '02.11.2026', '07.11.2026', '16.11.2026', '30.11.2026', '07.12.2026', '26-11/01', '@'):
            self.assertNotIn(marker, rendered)
        self.assertIsNone(re.search(r'\b\d{10,20}\b', rendered))
        with ZipFile(source) as archive:
            self.assertEqual(len(ET.fromstring(archive.read('docProps/core.xml'))), 0)
