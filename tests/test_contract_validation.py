import unittest
from types import SimpleNamespace

from src.integrations.contract_terms import ContractInputError
from src.integrations.contract_validation import validate_parties


def party(inn, account=None, bank="Общий банк"):
    return SimpleNamespace(inn=inn, bank_details=SimpleNamespace(account=account, bank_name=bank))


class PartyValidationTests(unittest.TestCase):
    def test_different_companies_cannot_share_settlement_account(self):
        with self.assertRaisesRegex(ContractInputError, "расчётный счёт"):
            validate_parties(party("0012345673", "40702810500000000111"),
                             party("0012345680", "40702810500000000111"))

    def test_shared_bank_with_different_accounts_is_allowed(self):
        validate_parties(party("0012345673", "40702810500000000111"),
                         party("0012345680", "40702810900000000222"))

    def test_missing_optional_bank_details_are_not_a_duplicate(self):
        validate_parties(party("0012345673"), party("0012345680"))
        validate_parties(SimpleNamespace(inn="0012345673", bank_details=None), party("0012345680"))

    def test_same_legal_entity_is_rejected(self):
        with self.assertRaisesRegex(ContractInputError, "ИНН"):
            validate_parties(party("0012345673"), party("0012345673"))
