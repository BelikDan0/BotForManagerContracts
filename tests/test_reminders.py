from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as Row
import unittest

from src.integrations.reminders import balance_status, local_day, reminder_stage


class ReminderCalendarTests(unittest.TestCase):
    def test_chain_and_restart_catch_up(self):
        due = date(2026, 12, 10)
        for offset, expected in [(-4,None),(-3,'before'),(-2,'before'),(-1,'before'),(0,'due'),
                                 (1,'debt'),(2,'debt'),(3,'late'),(30,'late')]:
            with self.subTest(offset=offset):
                self.assertEqual(reminder_stage(due,due+timedelta(days=offset)),expected)
        self.assertIsNone(reminder_stage(None,due))

    def test_moscow_date_and_send_hour(self):
        self.assertIsNone(local_day(datetime(2026,12,1,5,59,tzinfo=timezone.utc)))
        self.assertEqual(local_day(datetime(2026,12,1,6,tzinfo=timezone.utc)),date(2026,12,1))
        self.assertEqual(local_day(datetime(2026,11,30,21,tzinfo=timezone.utc),0),date(2026,12,1))
        with self.assertRaises(ValueError):
            local_day(datetime(2026,12,1))

    def test_partial_and_full_payment_debt_are_independent_of_work(self):
        row = Row(amount_due=Decimal('30000'),amount_paid=Decimal('20000'),due_date=date(2026,12,1))
        self.assertEqual(balance_status([row],date(2026,12,1)),'ожидает')
        self.assertEqual(balance_status([row],date(2026,12,2)),'задолженность')
        row.amount_paid = Decimal('30000')
        self.assertEqual(balance_status([row],date(2026,12,2)),'ок')
        row.amount_paid = Decimal('40000')
        self.assertEqual(balance_status([row],date(2026,12,2)),'ок')

    def test_future_and_event_obligations_are_not_debt(self):
        rows = [Row(amount_due=Decimal('30'),amount_paid=Decimal('30'),due_date=date(2026,1,1)),
                Row(amount_due=Decimal('70'),amount_paid=Decimal('0'),due_date=None)]
        self.assertEqual(balance_status(rows,date(2026,12,1)),'ожидает')
