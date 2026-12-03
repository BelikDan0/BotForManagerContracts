from dataclasses import replace
from pathlib import Path
import re
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.contract_templates import (
    SeoDetails, parse_seo_details, validate_seo_card, missing_seo_card_fields, detect_template_profile, template_path, terms_example, validate_template_terms,
)
from src.integrations.contract_terms import ContractInputError, parse_contract_terms
from src.integrations.docx_template import PLACEHOLDER, render_docx_package
from src.integrations.template_import import NS, paragraph_text


def paragraphs(path):
    with ZipFile(path) as archive:
        return ET.fromstring(archive.read('word/document.xml')).findall('.//w:p', NS)


def details():
    return SeoDetails('г. Учебный город', 'Учебная область', 'директора Учебного А.А., действующего на основании Устава',
                      'именуемый', 'https://one.test; https://two.test', 'учебный запрос; другой запрос')


def synthetic_card(name, *, ip):
    fields = ("address", "phone", "email", "bank_name", "account", "correspondent_account", "bik", "signer_name", "signer_position")
    result = {field: "Учебное значение" for field in fields}
    result.update(legal_entity_name=name, inn="001500000498" if ip else "0012345673",
                  ogrn="313000000004101" if ip else "1130000000107")
    if not ip:
        result["kpp"] = "001201001"
    return result


class SeoTemplateTests(unittest.TestCase):
    def test_profile_detects_renamed_configured_file(self):
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            configured = Path(directory) / "custom.docx"
            shutil.copyfile(template_path("seo"), configured)
            self.assertEqual(detect_template_profile(configured), "seo")
            self.assertEqual(detect_template_profile(template_path("geo")), "geo")
            self.assertIsNone(detect_template_profile(None))

    def test_profile_reads_split_runs_and_rejects_mixed_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom.docx"
            def write(content):
                with ZipFile(path, "w") as archive:
                    archive.writestr("word/document.xml", '<w:document xmlns:w="' + NS["w"] + '"><w:body>' + content + '</w:body></w:document>')
            write('<w:p><w:r><w:t>{{ se</w:t></w:r><w:r><w:t>o.city }}</w:t></w:r></w:p>')
            self.assertEqual(detect_template_profile(path), "seo")
            write('<w:p><w:r><w:t>{{ seo.city }} {{ geo.city }}</w:t></w:r></w:p>')
            with self.assertRaises(ContractInputError):
                detect_template_profile(path)
            write('<w:p><w:r><w:t>{{ client.name }}</w:t></w:r></w:p>')
            self.assertIsNone(detect_template_profile(path))

    def test_seo_example_amount_is_55000_and_renders_in_both_locations(self):
        from decimal import Decimal
        from src.integrations.contract_templates import money_in_russian
        terms = parse_contract_terms(terms_example("seo"))
        self.assertEqual(terms.amount, Decimal("55000.00"))
        amount = money_in_russian(terms.amount)
        self.assertEqual(amount, "55 000 (пятьдесят пять тысяч) рублей 00 копеек")
        text = '\n'.join(map(paragraph_text, paragraphs(template_path("seo"))))
        values = {key: "Учебное значение" for key in PLACEHOLDER.findall(text)}
        values["contract.amount_full"] = amount
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "contract.docx"
            render_docx_package(template_path("seo"), output, values)
            rendered = '\n'.join(map(paragraph_text, paragraphs(output)))
            self.assertEqual(rendered.count(amount), 2)
            self.assertNotIn("60 000", rendered)

    def test_terms_reject_conflicting_service_payment_and_period(self):
        terms = parse_contract_terms(terms_example('seo'))
        validate_template_terms('seo', terms)
        for changed in (replace(terms, services='GEO'), replace(terms, billing_type='one_time'),
                        replace(terms, payment_terms='Постоплата'), replace(terms, end_date=terms.end_date.replace(day=31))):
            with self.assertRaises(ContractInputError):
                validate_template_terms('seo', changed)

    def test_kpp_depends_on_party_type_not_role(self):
        for customer in (True, False):
            ip = synthetic_card("ИП Учебный", ip=True)
            self.assertEqual(missing_seo_card_fields(ip, customer=customer), [])
            validate_seo_card(ip, customer=customer)
            legal = synthetic_card("ООО Учебное", ip=False)
            validate_seo_card(legal, customer=customer)
            with self.assertRaises(ContractInputError):
                validate_seo_card(dict(legal, kpp=""), customer=customer)
            with self.assertRaises(ContractInputError):
                validate_seo_card(dict(ip, ogrn="1234567890123"), customer=customer)
            with self.assertRaises(ContractInputError):
                validate_seo_card(dict(legal, ogrn="123456789012345"), customer=customer)
            with self.assertRaises(ContractInputError):
                validate_seo_card(dict(ip, account=""), customer=customer)

    def test_all_four_party_combinations_render_preambles_and_registration(self):
        from src.integrations.seo_parties import seo_party_values
        for customer_ip in (False, True):
            for executor_ip in (False, True):
                with self.subTest(customer_ip=customer_ip, executor_ip=executor_ip), tempfile.TemporaryDirectory() as directory:
                    customer = synthetic_card("ИП Учебный заказчик" if customer_ip else "ООО Учебный заказчик", ip=customer_ip)
                    executor = synthetic_card("ИП Учебный исполнитель" if executor_ip else "ООО Учебный исполнитель", ip=executor_ip)
                    data = replace(details(), customer_representative="лично" if customer_ip else "директора Заказчика А.А., действующего на основании Устава",
                                   executor_representative="лично" if executor_ip else "директора Исполнителя Б.Б., действующего на основании Устава")
                    text = '\n'.join(map(paragraph_text, paragraphs(template_path("seo"))))
                    values = {key: "Учебное значение" for key in PLACEHOLDER.findall(text)}
                    values.update(data.values())
                    values.update(seo_party_values(customer, executor, data))
                    for prefix, card in (("client", customer), ("executor", executor)):
                        values.update({prefix + "." + ("name" if key == "legal_entity_name" else key): value for key, value in card.items()})
                    output = Path(directory) / "contract.docx"
                    render_docx_package(template_path("seo"), output, values)
                    rendered = '\n'.join(map(paragraph_text, paragraphs(output)))
                    self.assertNotIn("{{", rendered)
                    for prefix, card, ip in (("client", customer, customer_ip), ("executor", executor, executor_ip)):
                        self.assertIn(values[f"seo.{prefix}_preamble"], rendered)
                        self.assertIn(("ОГРНИП: " if ip else "ОГРН: ") + card["ogrn"], rendered)
                        self.assertIn(values[f"seo.{prefix}_inn_details"], rendered)
                        if ip:
                            self.assertNotIn("КПП", values[f"seo.{prefix}_preamble"])
                            self.assertNotIn("КПП", values[f"seo.{prefix}_inn_details"])
                        else:
                            self.assertIn("в лице", values[f"seo.{prefix}_preamble"])
                    if customer_ip and executor_ip:
                        self.assertNotIn("КПП", rendered)
                        self.assertNotIn("в лице лично", rendered)

    def test_previously_configured_seo_copy_is_adapted_without_changing_source(self):
        from src.integrations.seo_parties import seo_party_values
        executor_clause = ("{{ executor.name }} (ОГРН {{ executor.ogrn }}, ИНН {{ executor.inn }}, "
                           "КПП {{ executor.kpp }}), в лице {{ seo.executor_representative }}, "
                           "именуемое в дальнейшем «Исполнитель»")
        client_clause = ("{{ client.name }}, ИНН {{ client.inn }}, ОГРНИП {{ client.ogrn }}, "
                         "{{ seo.customer_reference }} в дальнейшем «Заказчик»")
        old_paragraphs = [executor_clause + ", с одной стороны, и " + client_clause + ", с другой стороны,",
                          "ОГРНИП: {{ client.ogrn }} ИНН: {{ client.inn }}",
                          "ОГРН: {{ executor.ogrn }} ИНН/КПП: {{ executor.inn }} / {{ executor.kpp }}"]
        customer = synthetic_card("ООО Учебный заказчик", ip=False)
        executor = synthetic_card("ИП Учебный исполнитель", ip=True)
        data = replace(details(), customer_representative="директора Заказчика А.А., действующего на основании Устава", executor_representative="лично")
        values = seo_party_values(customer, executor, data)
        values.update({"client.ogrn": customer["ogrn"], "executor.ogrn": executor["ogrn"]})
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / "configured.docx", Path(directory) / "result.docx"
            with ZipFile(source, "w") as archive:
                archive.writestr("word/document.xml", '<w:document xmlns:w="' + NS["w"] + '"><w:body>' +
                                 ''.join('<w:p><w:r><w:t>' + text + '</w:t></w:r></w:p>' for text in old_paragraphs) +
                                 '</w:body></w:document>')
            original = source.read_bytes()
            render_docx_package(source, output, values)
            text = '\n'.join(map(paragraph_text, paragraphs(output)))
            self.assertIn(values["seo.client_preamble"], text)
            self.assertIn(values["seo.executor_preamble"], text)
            self.assertIn("ОГРН: " + customer["ogrn"], text)
            self.assertIn("ОГРНИП: " + executor["ogrn"], text)
            self.assertNotIn("в лице лично", text)
            self.assertEqual(source.read_bytes(), original)

    def test_legal_entity_representatives_are_not_invented(self):
        from src.integrations.seo_parties import seo_party_values
        customer = synthetic_card("ООО Учебный заказчик", ip=False)
        executor = synthetic_card("ИП Учебный исполнитель", ip=True)
        with self.assertRaisesRegex(ContractInputError, "Заказчик"):
            seo_party_values(customer, executor, details())
        with self.assertRaisesRegex(ContractInputError, "Исполнитель"):
            seo_party_values(synthetic_card("ИП Учебный заказчик", ip=True), customer,
                             replace(details(), executor_representative="лично"))

    def test_details_validation(self):
        item = details()
        self.assertEqual(item.city, 'Учебный город')
        for field, value in [('sites', 'https://one.test'), ('sites', 'https://one.test; https://one.test/'),
                             ('sites', 'javascript:alert(1); https://two.test'), ('queries', 'а; А'),
                             ('queries', '{{ client.inn }}'), ('customer_reference', 'заказчик')]:
            with self.subTest(field=field, value=value), self.assertRaises(ContractInputError):
                replace(item, **{field: value})
        text = ('Город: Учебный город\nРегион: Учебная область\nПредставитель исполнителя: директора А\n'
                'Обозначение заказчика: именуемый\nСайты: https://one.test; https://two.test\nЗапросы: запрос')
        self.assertEqual(parse_seo_details(text).queries, 'запрос')
        with self.assertRaises(ContractInputError):
            parse_seo_details(text + '\nГород: Другое')

    def test_sanitized_template_and_complete_render_preserve_work_table(self):
        source = template_path('seo')
        text = '\n'.join(map(paragraph_text, paragraphs(source)))
        self.assertIsNone(re.search(r'\b\d{10,20}\b|[\w.-]+@[\w.-]+', text))
        for value in ('Кузнецова', 'Лебедев', 'Южноморск', 'hlebny-dvor', 'Эталон', '40 000'):
            self.assertNotIn(value, text)
        self.assertEqual(text.count('{{ client.signer_name }}'), 2)
        self.assertEqual(text.count('{{ executor.signer_name }}'), 2)
        values = {key: 'Учебное значение' for key in PLACEHOLDER.findall(text)}
        values.update(details().values())
        values.update({'contract.number': 'SEO-TEST', 'contract.amount_full': '61 234 (шестьдесят одна тысяча двести тридцать четыре) рубля 56 копеек'})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'rendered.docx'
            render_docx_package(source, output, values)
            result = '\n'.join(map(paragraph_text, paragraphs(output)))
            self.assertNotIn('{{', result)
            self.assertEqual(result.count('SEO-TEST'), 2)
            self.assertEqual(result.count(values['contract.amount_full']), 2)
            self.assertEqual(result.count('https://one.test'), 2)
            self.assertIn('г. Учебный город', result)
            self.assertIn('Регион продвижения – Учебная область.', result)
            for clause in ('не позднее 5 (пяти) банковских дней', 'до 200 запросов суммарно',
                           'до 30 страниц/период', 'до 4 текстов', '11.1. Договор'):
                self.assertIn(clause, result)
        with ZipFile(source) as archive:
            self.assertEqual(len(ET.fromstring(archive.read('docProps/core.xml'))), 0)

    def test_empty_site_prevents_output(self):
        source = template_path('seo')
        text = '\n'.join(map(paragraph_text, paragraphs(source)))
        values = {key: 'Учебное значение' for key in PLACEHOLDER.findall(text)}
        values['seo.site_1'] = ''
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'bad.docx'
            with self.assertRaises(ContractInputError):
                render_docx_package(source, output, values)
            self.assertFalse(output.exists())
