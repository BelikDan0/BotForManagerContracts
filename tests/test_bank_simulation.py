"""Money rules run with the standard library; no bank or Google calls."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

from src.integrations.bank_simulation import Receipt, allocate, balances, business_today, mentions_contract, money


def obligation(key, due, paid='0', day=None):
    return SimpleNamespace(id=key, amount_due=Decimal(due), amount_paid=Decimal(paid), due_date=day)


class BankMoneyTests(unittest.TestCase):
    def test_tz_business_day(self):
        self.assertIsInstance(business_today(), date)

    def test_spec_advance_partial_and_remaining(self):
        rows = [obligation(1, '30000', day=date(2026, 11, 1)), obligation(2, '30000', day=date(2026, 12, 1))]
        allocation, excess = allocate(Decimal('20000'), rows)
        self.assertEqual(allocation, [(1, Decimal('20000'))])
        self.assertEqual(excess, Decimal('0'))
        rows[0].amount_paid = Decimal('20000')
        self.assertEqual(balances(rows, date(2026, 11, 16)), (Decimal('20000'), Decimal('40000'), Decimal('10000')))

    def test_full_payment_spans_schedule(self):
        self.assertEqual(allocate(Decimal('60000'), [obligation(1, '30000'), obligation(2, '30000')]),
                         ([(1, Decimal('30000')), (2, Decimal('30000'))], Decimal('0')))

    def test_excess_not_added_to_obligations(self):
        self.assertEqual(allocate(Decimal('61000'), [obligation(1, '60000')]), ([(1, Decimal('60000'))], Decimal('1000')))

    def test_already_paid_contract_retains_new_money_as_excess(self):
        self.assertEqual(allocate(Decimal('100'), [obligation(1, '60000', '60000')]), ([], Decimal('100')))

    def test_chronology_then_id_and_event_last(self):
        rows = [obligation(1, '100'), obligation(3, '100', day=date(2026, 1, 2)),
                obligation(2, '100', day=date(2026, 1, 1))]
        self.assertEqual(allocate(Decimal('150'), rows)[0], [(2, Decimal('100')), (3, Decimal('50'))])

    def test_due_today_not_overdue_and_events_not_guessed(self):
        today = date(2026, 11, 16)
        rows = [obligation(1, '100', day=today), obligation(2, '100'),
                obligation(3, '100', '20', today - timedelta(days=1))]
        self.assertEqual(balances(rows, today), (Decimal('20'), Decimal('280'), Decimal('80')))

    def test_exact_kopecks(self):
        self.assertEqual(allocate(Decimal('.03'), [obligation(1, '.01'), obligation(2, '.01')]),
                         ([(1, Decimal('.01')), (2, Decimal('.01'))], Decimal('.01')))

    def test_invalid_amounts(self):
        for value in ['0', '-1', 'NaN', 'sNaN', 'Infinity', '.001', '10000000000000000', 'abc', None]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                money(value)

    def test_valid_money(self):
        self.assertEqual(money('20.10'), Decimal('20.10'))

    def test_contract_number_boundaries(self):
        self.assertTrue(mentions_contract('Оплата по договору № ТЕСТ-12 от 01.01.2026', 'ТЕСТ-12'))
        for purpose in ['№ ТЕСТ-123', '№ ТЕСТ-12/1', '№ ТЕСТ-12-А', '№ ТЕСТ-12.1']:
            self.assertFalse(mentions_contract(purpose, 'ТЕСТ-12'))
        self.assertFalse(mentions_contract('Оплата', ''))

    def test_receipt_validation(self):
        receipt = Receipt('demo:custom:test-1', 'ООО Тест', '0123456789', Decimal('20'), business_today(), 'Оплата № ТЕСТ-1')
        receipt.validate()
        for change in [dict(amount=Decimal('0')), dict(payer_inn='123'), dict(payer_name=''),
                       dict(purpose=''), dict(currency='USD'), dict(operation_id='bad id'),
                       dict(payment_date=business_today() + timedelta(days=1))]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                Receipt(**{**receipt.__dict__, **change}).validate()

    def test_allocation_conservation_across_many_amounts(self):
        rows = [obligation(1, '100', '20'), obligation(2, '150', '50'), obligation(3, '70')]
        for kopecks in range(1, 40000, 79):
            amount = Decimal(kopecks) / 100
            allocation, excess = allocate(amount, rows)
            self.assertEqual(sum((v for _, v in allocation), Decimal('0')) + excess, amount)
            self.assertLessEqual(sum((v for _, v in allocation), Decimal('0')), Decimal('250'))
            self.assertGreaterEqual(excess, 0)
        self.assertEqual(rows[0].amount_paid, Decimal('20'))  # Planning never mutates data.
