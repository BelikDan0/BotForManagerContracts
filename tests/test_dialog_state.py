from copy import deepcopy
import unittest

from src.integrations.dialog_state import checkpoint, dialog_data, dialog_key


class DialogStateTests(unittest.TestCase):
    def test_menu_search_and_file_preview_keep_questionnaire_for_resume(self):
        data = {"owner_id": 42, "request_id": "synthetic", "customer": {"inn": "0012345673"},
                "terms_text": "Учебные условия", "nonce": "old", "prompt_id": 7}
        state, saved = checkpoint("ContractWizard:terms", data, None, {})
        # Roundtrip represents storage across independent process instances.
        for active, active_data in [(None, {}), ("WorkspaceSearch:query", {"desk_query": "Учебный"}),
                                    ("CardDialog:choosing_party", {"file_id": "synthetic"})]:
            state, saved = checkpoint(active, active_data, state, dialog_data(saved))
        self.assertEqual(state, "ContractWizard:terms")
        self.assertEqual(saved, data)
        self.assertEqual(saved["customer"]["inn"], "0012345673")

    def test_completion_clears_saved_questionnaire_to_prevent_duplicate_creation(self):
        self.assertEqual(checkpoint("ContractWizard:complete", {"contract_id": 9},
                                    "ContractWizard:confirm", {"request_id": "synthetic"}), (None, {}))

    def test_prepared_staff_questionnaire_is_resumable_and_detached(self):
        data = {"request_id": "synthetic", "customer": {"inn": "0012345673"}}
        state, saved = checkpoint("ContractWizard:prepared", data, None, {})
        data["customer"]["inn"] = "changed"
        self.assertEqual(state, "ContractWizard:prepared")
        self.assertEqual(saved["customer"]["inn"], "0012345673")

    def test_storage_keys_isolate_every_conversation_dimension(self):
        base = [1, 42, 42, None, None, "default"]
        keys = {dialog_key(*base)}
        for index, value in enumerate([2, 43, 44, 5, "business", "other"]):
            changed = deepcopy(base)
            changed[index] = value
            keys.add(dialog_key(*changed))
        self.assertEqual(len(keys), 7)

    def test_invalid_or_oversized_data_is_rejected(self):
        for data in (["not a mapping"], {"x": float("nan")}, {"x": "я" * (256 * 1024)}):
            with self.assertRaises(ValueError):
                dialog_data(data)


class DatabaseChoiceSerializationTests(unittest.TestCase):
    class DatabaseRow:
        """Reproduces SQLAlchemy Row's sequence protocol, without JSON support."""
        def __init__(self, *values):
            self.values = values

        def __iter__(self):
            return iter(self.values)

    def test_raw_database_rows_reproduce_the_reported_type_error(self):
        with self.assertRaises(TypeError):
            dialog_data({'brand_choices': [self.DatabaseRow(1, 'Synthetic brand')]})

    def test_brand_choices_are_json_safe_and_keep_numeric_ids(self):
        from src.integrations.dialog_state import choice_pairs
        choices = choice_pairs([self.DatabaseRow(1, 'Synthetic brand')])
        data = dialog_data({'brand_choices': choices})
        self.assertEqual(data, {'brand_choices': [[1, 'Synthetic brand']]})
        self.assertEqual(dict(data['brand_choices'])[1], 'Synthetic brand')

    def test_manager_choices_survive_checkpoint_and_restart(self):
        from src.integrations.dialog_state import choice_pairs
        data = dialog_data({'owner_id': 42, 'request_id': 'synthetic-crm',
            'manager_choices': choice_pairs([self.DatabaseRow(901, 'Synthetic manager')]),
            'manager_next': 901, 'template_profile': 'crm'})
        state, saved = checkpoint('ContractWizard:manager', data, None, {})
        restored = dialog_data(saved)
        self.assertEqual(state, 'ContractWizard:manager')
        self.assertEqual(dict(restored['manager_choices'])[901], 'Synthetic manager')
        self.assertEqual(restored['manager_next'], 901)

    def test_empty_choices_still_work_for_first_contract(self):
        from src.integrations.dialog_state import choice_pairs
        self.assertEqual(dialog_data({'brand_choices': choice_pairs([])}), {'brand_choices': []})

    def test_conversion_does_not_mutate_labels_or_stringify_invalid_objects(self):
        from src.integrations.dialog_state import choice_pairs
        for values in [(True, 'name'), ('1', 'name'), (0, 'name'), (1, object())]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                choice_pairs([self.DatabaseRow(*values)])
