import unittest

from src.integrations.registry_presentation import overview_status, sync_notice


class RegistryPresentationTests(unittest.TestCase):
    def test_project_and_contract_archive_override_pause_and_activation(self):
        expected = {
            "в работе": ["Активен", "На паузе", "Архив"],
            "на паузе": ["На паузе", "На паузе", "Архив"],
            "завершен": ["Архив", "Архив", "Архив"],
        }
        for project, labels in expected.items():
            for registry, label in zip(("active", "paused", "archived"), labels):
                with self.subTest(project=project, registry=registry):
                    self.assertEqual(overview_status(project, registry), label)

    def test_disabled_and_mock_exports_never_claim_a_google_write(self):
        for enabled, mock in ((False, False), (False, True), (True, True)):
            self.assertIn("не обновляется", sync_notice(enabled=enabled, mock=mock))
        self.assertIn("фоном", sync_notice(enabled=True, mock=False))
        self.assertIn("/registry_status", sync_notice(enabled=True, mock=False))
        self.assertIn("сводок «Клиенты»/«Архив» выключено",
                      sync_notice(enabled=True, mock=False, overviews_enabled=False))
