"""Bank-side statement pagination and replay are independent of contract sums."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

from src.integrations.bank_simulation import business_today
from src.integrations.bank_statement import page_from_ledger


def operation(key, amount='100', day=None):
    return SimpleNamespace(id=key, operation_id=f'demo:custom:{key}', payer_name='Synthetic payer',
        payer_inn='0123456789', amount=Decimal(amount), currency='RUB', payment_date=day or business_today(), purpose='Оплата № TEST-1')


class BankStatementTests(unittest.TestCase):
    def test_pagination_no_gaps(self):
        rows = [operation(i) for i in [4, 1, 9, 2, 5]]
        first = page_from_ledger(rows, '0', 2, Decimal('500'))
        self.assertEqual([r.operation_id for r in first.operations], ['demo:custom:1', 'demo:custom:2'])
        self.assertTrue(first.has_more)
        second = page_from_ledger(rows, first.cursor, 2, first.balance)
        self.assertEqual([r.operation_id for r in second.operations], ['demo:custom:4', 'demo:custom:5'])
        third = page_from_ledger(rows, second.cursor, 2, first.balance)
        self.assertEqual([r.operation_id for r in third.operations], ['demo:custom:9'])
        self.assertFalse(third.has_more)

    def test_no_new_operations_preserves_cursor_and_balance(self):
        page = page_from_ledger([operation(1)], '1', 100, Decimal('100'))
        self.assertEqual(page.operations, ())
        self.assertEqual(page.cursor, '1')
        self.assertEqual(page.balance, Decimal('100'))
        self.assertFalse(page.has_more)

    def test_replay_preserves_bank_operation_id(self):
        rows = [operation(1), operation(2)]
        first = page_from_ledger(rows, '0', 100, Decimal('200'))
        replay = page_from_ledger(rows, '0', 100, Decimal('200'))
        self.assertEqual(first.operations, replay.operations)

    def test_late_backdated_operation_is_not_lost(self):
        rows = [operation(1), operation(2, day=business_today() - timedelta(days=30))]
        page = page_from_ledger(rows, '1', 100, Decimal('200'))
        self.assertEqual([r.operation_id for r in page.operations], ['demo:custom:2'])

    def test_balance_is_bank_account_balance_not_page_sum(self):
        page = page_from_ledger([operation(1, '20'), operation(2, '30')], '0', 1, Decimal('50'))
        self.assertEqual(page.balance, Decimal('50'))
        self.assertEqual(page.operations[0].amount, Decimal('20'))

    def test_cursor_is_insertion_order_not_payment_date(self):
        rows = [operation(20, day=business_today() - timedelta(days=10)), operation(10)]
        page = page_from_ledger(rows, '0', 1, Decimal('200'))
        self.assertEqual(page.cursor, '10')
        self.assertEqual(page.operations[0].operation_id, 'demo:custom:10')

    def test_invalid_cursor_and_limit(self):
        for cursor, limit in [('abc', 100), ('-1', 100), ('0', 0), ('0', -1)]:
            with self.subTest(cursor=cursor, limit=limit), self.assertRaises(ValueError):
                page_from_ledger([], cursor, limit, Decimal('0'))

    def test_last_full_page_needs_no_extra_page(self):
        page = page_from_ledger([operation(1), operation(2)], '0', 2, Decimal('200'))
        self.assertFalse(page.has_more)
        self.assertEqual(page.cursor, '2')
