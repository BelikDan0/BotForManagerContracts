import unittest

from src.integrations.project_inputs import positive_id, registry_status, work_status


class ProjectInputTests(unittest.TestCase):
    def test_russian_activation_words_work_in_both_commands(self):
        for text in ("актив", "Активен", "АКТИВНЫЙ", "active"):
            self.assertEqual(work_status(text), "в работе")
            self.assertEqual(registry_status(text), "active")

    def test_work_and_registry_statuses_are_separate(self):
        self.assertEqual(work_status("в_работе"), "в работе")
        self.assertEqual(work_status("На паузе"), "на паузе")
        self.assertEqual(work_status("completed"), "завершен")
        self.assertEqual(registry_status("Архив"), "archived")
        for text in ("signed", "оплачен", "paid", "получены деньги"):
            with self.assertRaises(ValueError):
                work_status(text)
            with self.assertRaises(ValueError):
                registry_status(text)

    def test_identifiers_must_fit_the_actual_db_columns(self):
        self.assertEqual(positive_id("12"), 12)
        self.assertEqual(positive_id("1214370653", telegram=True), 1214370653)
        for text in ("0", "-1", "+1", "1; DELETE", "true", "2147483648", "１"):
            with self.assertRaises(ValueError):
                positive_id(text)
        with self.assertRaises(ValueError):
            positive_id("9223372036854775808", telegram=True)


if __name__ == "__main__":
    unittest.main()
