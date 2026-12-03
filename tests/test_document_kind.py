import unittest

from src.integrations.document_kind import detect_document_kind, document_inns


class DocumentKindTests(unittest.TestCase):
    def test_contract_with_two_parties_is_never_a_card(self):
        text = "ДОГОВОР № ТЕСТ\nЗаказчик: ООО Учебный клиент ИНН 0014000032\nИсполнитель: ООО Учебное агентство ИНН 0012345673"
        self.assertEqual(detect_document_kind(text), "contract")

    def test_contract_without_inns_still_needs_party_selection(self):
        self.assertEqual(detect_document_kind("Договор оказания услуг\nУчебный текст"), "contract")

    def test_single_card_is_automatic(self):
        text = "Карточка предприятия\nООО Учебная компания\nИНН/КПП: 0014000032 / 001401001\nАдрес: Учебный\nБИК: 040000001"
        self.assertEqual(detect_document_kind(text), "company_card")

    def test_repeated_inn_does_not_mean_two_companies(self):
        text = "ИНН: 0014000032\nКПП: 001401001\nАдрес: Учебный\nИНН 0014000032"
        self.assertEqual(len(document_inns(text)), 1)
        self.assertEqual(detect_document_kind(text), "company_card")

    def test_spaced_twelve_digit_inn(self):
        self.assertEqual(document_inns("ИНН: 123 456 789 012"), {"123456789012"})

    def test_unknown_and_multiple_cards_require_clarification(self):
        for text in ("Техническое задание", "ИНН 0014000032", "ИНН 0014000032\nИНН 0012345673\nКПП\nАдрес"):
            self.assertEqual(detect_document_kind(text), "unknown")


if __name__ == "__main__":
    unittest.main()
