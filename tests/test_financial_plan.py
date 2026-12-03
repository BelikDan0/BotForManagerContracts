"""Exact amounts, event-based deadlines and no speculative future accruals."""
from dataclasses import replace
from datetime import date
from decimal import Decimal
import unittest

from src.integrations.contract_terms import ContractInputError, ContractTerms
from src.integrations.financial_plan import (
    build_financial_plan, needs_explicit_schedule, parse_explicit_schedule,
)


def terms(billing="one_time", amount="95000.00"):
    return ContractTerms("TEST-1", date(2026, 11, 14), date(2026, 12, 1), date(2026, 12, 30),
                         "Учебная услуга", Decimal(amount), billing, "Подтверждённые условия")


class FinancialPlanTests(unittest.TestCase):
    def test_site_has_one_service_and_two_exact_halves_without_guessed_dates(self):
        plan = build_financial_plan(terms(), "site")
        self.assertEqual(len(plan.services), 1)
        self.assertEqual([row.amount for row in plan.payments], [Decimal("47500.00")] * 2)
        self.assertEqual([row.due_event for row in plan.payments], ["agreement_signed", "acceptance_act_signed"])
        self.assertTrue(all(row.due_date is None and row.day_type == "working" and row.offset_days == 3 for row in plan.payments))
        self.assertIn("календарная дата пока неизвестна", plan.summary())

    def test_site_rejects_half_kopeck_and_wrong_billing(self):
        for invalid in (terms(amount="95000.01"), terms("monthly")):
            with self.assertRaises(ContractInputError):
                build_financial_plan(invalid, "site")

    def test_site_money_remains_decimal_even_for_large_amounts(self):
        plan = build_financial_plan(terms(amount="99999999999999.98"), "site")
        self.assertEqual(sum(row.amount for row in plan.payments), Decimal("99999999999999.98"))
        self.assertEqual(plan.payments[0].serialize()["amount"], "49999999999999.99")
        self.assertIsNone(plan.payments[0].serialize()["due_date"])

    def test_direct_keeps_initial_recurring_and_ai_prices_separate(self):
        plan = build_financial_plan(terms("monthly", "120000"), "direct", details={
            "setup_amount": "50000", "recurring_amount": "25000", "ai_amount": "70000",
        })
        self.assertEqual([service.amount for service in plan.services], [Decimal("50000"), Decimal("70000")])
        self.assertEqual([service.billing_type for service in plan.services], ["monthly", "one_time"])
        self.assertEqual(plan.services[0].scope["recurring_amount"], "25000.00")
        self.assertFalse(plan.services[0].scope["automatic_renewal_accrual"])
        self.assertEqual(sum(row.amount for row in plan.payments), Decimal("120000"))
        self.assertEqual([row.key for row in plan.payments], ["direct_initial", "ai_initial"])
        self.assertTrue(all(row.due_date is None and row.day_type == "banking" for row in plan.payments))

    def test_direct_rejects_missing_nonfinite_and_mismatched_prices(self):
        for extra in ({}, {"setup_amount": "NaN", "recurring_amount": "25000", "ai_amount": "70000"},
                      {"setup_amount": "50000", "recurring_amount": "25000", "ai_amount": "60000"}):
            with self.assertRaises(ContractInputError):
                build_financial_plan(terms("monthly", "120000"), "direct", details=extra)

    def test_geo_and_seo_have_different_banking_day_offsets(self):
        for profile, offset in (("geo", 7), ("seo", 5)):
            plan = build_financial_plan(terms("monthly", "55000"), profile)
            self.assertEqual(len(plan.payments), 1)
            self.assertEqual(plan.payments[0].offset_days, offset)
            self.assertEqual(plan.payments[0].due_event, "invoice_or_period_start")
            self.assertIsNone(plan.payments[0].due_date)

    def test_crm_initial_payment_is_tied_to_signature_not_document_date(self):
        plan = build_financial_plan(terms("monthly", "55000"), "crm")
        self.assertEqual(plan.payments[0].due_event, "agreement_signed")
        self.assertEqual(plan.payments[0].offset_days, 3)
        self.assertEqual(plan.payments[0].period_start, date(2026, 12, 1))

    def test_long_crm_requires_explicit_periods_instead_of_one_monthly_fee_for_whole_term(self):
        value = replace(terms("monthly", "55000"), end_date=date(2027, 1, 30))
        self.assertTrue(needs_explicit_schedule("crm", value))
        with self.assertRaises(ContractInputError):
            build_financial_plan(value, "crm")

    def test_unknown_terms_require_explicit_dates_not_an_ai_guess(self):
        with self.assertRaises(ContractInputError):
            build_financial_plan(terms(), None)

    def test_explicit_one_time_partial_payments_balance_and_serialize(self):
        schedule = parse_explicit_schedule(
            "Аванс | 20000 | 20.11.2026 | 01.12.2026 | 30.12.2026\n"
            "Остаток | 75000 | 31.12.2026 | 01.12.2026 | 30.12.2026", terms(),
        )
        plan = build_financial_plan(terms(), None, explicit_schedule=schedule)
        self.assertEqual([row.key for row in plan.payments], ["manual_1", "manual_2"])
        self.assertEqual(plan.payments[0].due_date, date(2026, 11, 20))
        self.assertTrue(all(row.due_event is None for row in plan.payments))

    def test_each_explicit_month_has_its_own_fee_not_total_divided_by_months(self):
        value = replace(terms("monthly", "55000"), end_date=date(2027, 1, 31))
        schedule = parse_explicit_schedule(
            "Декабрь | 55000 | 05.12.2026 | 01.12.2026 | 31.12.2026\n"
            "Январь | 55000 | 05.01.2027 | 01.01.2027 | 31.01.2027", value,
        )
        plan = build_financial_plan(value, "crm", explicit_schedule=schedule)
        self.assertEqual(sum(row.amount for row in plan.payments), Decimal("110000"))

    def test_missing_days_overlaps_wrong_totals_and_bad_dates_are_rejected(self):
        for text in (
            "Оплата | 1 | 05.12.2026 | 01.12.2026 | 30.12.2026",
            "Оплата | 95000 | 32.12.2026 | 01.12.2026 | 30.12.2026",
            "Оплата | 95000 | 05.12.2026 | 02.12.2026 | 30.12.2026",
            "Оплата | 95000 | 05.12.2026 | 01.12.2026 | 31.12.2026",
            "Оплата | NaN | 05.12.2026 | 01.12.2026 | 30.12.2026", "just words",
        ):
            with self.subTest(text=text), self.assertRaises(ContractInputError):
                parse_explicit_schedule(text, terms())
        value = replace(terms("monthly", "55000"), end_date=date(2027, 1, 31))
        for second_start in ("31.12.2026", "02.01.2027"):
            with self.assertRaises(ContractInputError):
                parse_explicit_schedule(
                    "Месяц 1 | 55000 | 05.12.2026 | 01.12.2026 | 31.12.2026\n"
                    f"Месяц 2 | 55000 | 05.01.2027 | {second_start} | 31.01.2027", value)

    def test_explicit_dates_cannot_override_standard_template_triggers(self):
        schedule = parse_explicit_schedule("Оплата | 95000 | 05.12.2026 | 01.12.2026 | 30.12.2026", terms())
        with self.assertRaises(ContractInputError):
            build_financial_plan(terms(), "site", explicit_schedule=schedule)


if __name__ == "__main__":
    unittest.main()
