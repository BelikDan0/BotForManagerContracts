from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.contract_templates import (
    GEO_PAYMENT_TERMS, GeoDetails, money_in_russian, parse_geo_details,
    template_path, terms_example, validate_template_terms,
)
from src.integrations.contract_terms import ContractInputError, parse_contract_terms
from src.integrations.docx_template import PLACEHOLDER, render_docx_package
from src.integrations.template_import import NS, W, paragraph_text


def xml(path):
    with ZipFile(path) as archive:
        return ET.fromstring(archive.read("word/document.xml"))


def synthetic_values():
    text = "\n".join(paragraph_text(p) for p in xml(template_path("geo")).findall(".//w:p", NS))
    values = {key: "Учебное значение" for key in PLACEHOLDER.findall(text)}
    for prefix, inn in (("client", "0012345680"), ("executor", "0012345698")):
        values.update({prefix + ".name": "Учебное юрлицо " + prefix, prefix + ".inn": inn,
                       prefix + ".ogrn": "1000000000000", prefix + ".kpp": "001201001"})
    values.update({"contract.number": "TEST-NEW-42", "contract.date_long": "«01» декабря 2026 г.",
                   "contract.amount_full": money_in_russian(Decimal("61234.56")), "brand.name": "Учебный бренд",
                   "geo.city": "Учебный город", "geo.target_queries": "\n".join(f"{i}. учебный запрос {i}" for i in range(1, 6))})
    return values


class GeoTemplateTests(unittest.TestCase):
    def test_amount_words_and_kopecks(self):
        cases = {
            "50000": "50 000 (пятьдесят тысяч) рублей 00 копеек",
            "1.01": "1 (один) рубль 01 копейка",
            "2.02": "2 (два) рубля 02 копейки",
            "11.11": "11 (одиннадцать) рублей 11 копеек",
            "21000.25": "21 000 (двадцать одна тысяча) рублей 25 копеек",
            "2000000": "2 000 000 (два миллиона) рублей 00 копеек",
            "0.99": "0 (ноль) рублей 99 копеек",
        }
        for amount, expected in cases.items():
            with self.subTest(amount=amount):
                self.assertEqual(money_in_russian(Decimal(amount)), expected)

    def test_profile_rejects_contradictory_service_period_or_payment(self):
        terms = parse_contract_terms(terms_example("geo"))
        validate_template_terms("geo", terms)
        for different in (
            replace(terms, services="SEO"), replace(terms, billing_type="one_time"),
            replace(terms, end_date=terms.end_date.replace(day=31)), replace(terms, payment_terms="Постоплата"),
        ):
            with self.subTest(terms=different), self.assertRaises(ContractInputError):
                validate_template_terms("geo", different)

    def test_unprovided_templates_are_not_silently_replaced_with_geo(self):
        for kind in ("../geo", "unknown"):
            with self.subTest(kind=kind), self.assertRaises(ContractInputError):
                template_path(kind)

    def test_geo_details_require_unique_queries_and_explicit_representatives(self):
        details = parse_geo_details(
            "Город: Учебный город\nПредставитель заказчика: директора Учебного А.А., действующего на основании Устава\n"
            "Представитель исполнителя: директора Проверочного Б.Б., действующего на основании Устава\n"
            "Запросы: запрос а; запрос б; запрос в; запрос г; запрос д"
        )
        self.assertEqual(len(details.values()["geo.target_queries"].splitlines()), 5)
        with self.assertRaises(ContractInputError):
            replace(details, queries="один; один; один; один; один")
        with self.assertRaises(ContractInputError):
            replace(details, executor_representative="")

    def test_city_prefix_is_normalized_without_changing_city_name(self):
        for city in ("Сочи", "г. Сочи", "город Сочи", "г. г. Сочи"):
            details = GeoDetails(city, "директора А", "директора Б", "а; б; в; г; д")
            self.assertEqual(details.values()["geo.city"], "Сочи")
        with self.assertRaises(ContractInputError):
            GeoDetails("г.", "директора А", "директора Б", "а; б; в; г; д")
        self.assertEqual(GeoDetails("Городец", "директора А", "директора Б", "а; б; в; г; д").city, "Городец")

    def test_full_docx_render_replaces_preamble_annexes_and_both_parties(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "contract.docx"
            values = synthetic_values()
            render_docx_package(template_path("geo"), output, values)
            root = xml(output)
            text = "\n".join(paragraph_text(p) for p in root.findall(".//w:p", NS))
            self.assertNotIn("{{", text)
            self.assertEqual(text.count("TEST-NEW-42"), 3)
            self.assertEqual(text.count(values["contract.amount_full"]), 2)
            self.assertEqual(text.count("Учебное юрлицо executor"), 2)
            self.assertEqual(text.count("Учебное юрлицо client"), 3)
            self.assertIn(values["client.inn"], text)
            self.assertIn(values["executor.inn"], text)
            self.assertIn("5.2. " + GEO_PAYMENT_TERMS, text)
            self.assertIn("первый отчетный период (30 календарных дней)", text)
            self.assertNotIn("начиная со 2-го отчетного периода", text)
            self.assertIn("(каждый отчетный период)", text)
            tables = root.findall(".//w:tbl", NS)
            self.assertEqual(len(tables[0].findall("w:tr", NS)), 10)
            self.assertEqual(len(tables[1].findall("w:tr", NS)), 2)
            query = next(p for p in root.findall(".//w:p", NS) if paragraph_text(p).startswith("1. учебный запрос"))
            self.assertEqual(len(query.findall(".//w:br", NS)), 4)

    def test_all_four_party_types_in_original_and_configured_geo_form(self):
        from src.integrations.seo_parties import seo_party_values
        from tests.test_seo_template import synthetic_card
        for customer_ip in (False, True):
            for executor_ip in (False, True):
                with self.subTest(customer_ip=customer_ip, executor_ip=executor_ip), tempfile.TemporaryDirectory() as directory:
                    customer = synthetic_card("Учебное юрлицо client", ip=customer_ip)
                    executor = synthetic_card("Учебное юрлицо executor", ip=executor_ip)
                    details = GeoDetails("Учебный город", "лично" if customer_ip else "директора Заказчика А.А., действующего на основании Устава",
                                         "лично" if executor_ip else "директора Исполнителя Б.Б., действующего на основании Устава", "а; б; в; г; д")
                    values = synthetic_values()
                    values.update(details.values())
                    values.update(seo_party_values(customer, executor, details, namespace="geo"))
                    for prefix, card in (("client", customer), ("executor", executor)):
                        values.update({prefix + "." + ("name" if key == "legal_entity_name" else key): value for key, value in card.items()})
                        if len(card["inn"]) == 12:
                            values[prefix + ".kpp"] = ""
                    original = template_path("geo").read_bytes()
                    configured = Path(directory) / "configured.docx"
                    configured.write_bytes(original)
                    output = Path(directory) / "result.docx"
                    render_docx_package(configured, output, values)
                    text = "\n".join(paragraph_text(p) for p in xml(output).findall(".//w:p", NS))
                    self.assertNotIn("{{", text)
                    for prefix, ip in (("client", customer_ip), ("executor", executor_ip)):
                        self.assertIn(values["geo." + prefix + "_preamble"], text)
                        self.assertIn(values["geo." + prefix + "_inn_details"], text)
                        self.assertIn(("ОГРНИП: " if ip else "ОГРН: ") + values[prefix + ".ogrn"], text)
                    if customer_ip and executor_ip:
                        self.assertNotIn("КПП", text)
                    self.assertIn("5.2. " + GEO_PAYMENT_TERMS, text)
                    self.assertEqual(text.count(values["contract.amount_full"]), 2)
                    self.assertEqual(configured.read_bytes(), original)

    def test_empty_required_value_produces_no_output(self):
        with tempfile.TemporaryDirectory() as directory:
            values = synthetic_values()
            values["client.kpp"] = ""
            output = Path(directory) / "contract.docx"
            with self.assertRaisesRegex(ContractInputError, "client.kpp"):
                render_docx_package(template_path("geo"), output, values)
            self.assertFalse(output.exists())

    def test_inserted_values_are_not_reinterpreted_as_template_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            values = synthetic_values()
            values["executor.name"] = "{{ client.inn }}"
            output = Path(directory) / "contract.docx"
            render_docx_package(template_path("geo"), output, values)
            text = "\n".join(paragraph_text(p) for p in xml(output).findall(".//w:p", NS))
            self.assertIn("{{ client.inn }}", text)

    def test_reusable_asset_has_no_fixed_party_identifiers_or_metadata_author(self):
        root = xml(template_path("geo"))
        text = "\n".join(paragraph_text(p) for p in root.findall(".//w:p", NS))
        self.assertIsNone(re.search(r"\b\d{10,20}\b", text))
        self.assertNotIn("@", text)
        with ZipFile(template_path("geo")) as archive:
            core = ET.fromstring(archive.read("docProps/core.xml"))
            self.assertEqual(len(core), 0)


if __name__ == "__main__":
    unittest.main()
