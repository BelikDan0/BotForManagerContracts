"""Money conservation, explicit decisions and the refund boundary, without external SDKs."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import unittest

from src.integrations.payment_settlement import (SettlementError, amount, legacy_allocations,
    parse_input, signature, validate_allocation, validate_refund)

TODAY=date(2026,11,19)
ALLOCATION='счёт 4 = 20000\nсчёт 5 = 10000\nостаток = 5000\nоснование = Разбивка по письму плательщика'
REFUND='операция = test-refund-001\nдата = 19.11.2026\nзачёт 8 = 10000\nпереплата = 5000\nоснование = Вне бота выполнен возврат по соглашению'


class SettlementInputTests(unittest.TestCase):
    def test_explicit_split_accepts_only_an_exact_money_balance(self):
        data=parse_input(ALLOCATION,'allocation')
        self.assertEqual(validate_allocation(data,D('35000'),{'4':D('30000'),'5':D('10000')}),D('30000'))
        with self.assertRaises(SettlementError):
            validate_allocation(data,D('35000.01'),{'4':D('30000'),'5':D('10000')})
        with self.assertRaises(SettlementError):
            validate_allocation(data,D('35000'),{'4':D('19999.99'),'5':D('10000')})

    def test_cannot_silently_drop_remaining_receipt_money(self):
        with self.assertRaises(SettlementError):
            parse_input('счёт 4 = 20000\nоснование = Проверено','allocation')
        data=parse_input('счёт 4 = 20000\nостаток = 0\nоснование = Проверено','allocation')
        with self.assertRaises(SettlementError):
            validate_allocation(data,D('35000'),{'4':D('30000')})

    def test_unknown_invoice_or_wrong_receipt_allocation_is_rejected(self):
        with self.assertRaises(SettlementError):
            validate_allocation(parse_input(ALLOCATION,'allocation'),D('35000'),{'4':D('30000')})
        data=parse_input(REFUND,'refund',today=TODAY)
        with self.assertRaises(SettlementError):
            validate_refund(data,D('5000'),{'9':D('10000')},date(2026,11,1),D('35000'),D('0'))

    def test_repeated_invoice_alias_does_not_double_count(self):
        for extra in ['\nсчёт 4 = 1','\nсчет 4 = 1','\nостаток = 0']:
            with self.assertRaises(SettlementError):
                parse_input(ALLOCATION+extra,'allocation')
        with self.assertRaises(SettlementError):
            parse_input(REFUND+'\nзачет 8 = 1','refund',today=TODAY)

    def test_owner_reason_is_required_for_both_decisions(self):
        for text,kind in [('счёт 4 = 1\nостаток = 0','allocation'),
                          ('операция = REF-1\nдата = 19.11.2026\nпереплата = 1','refund')]:
            with self.assertRaises(SettlementError):
                parse_input(text,kind,today=TODAY)

    def test_does_not_accept_role_instructions_or_a_bank_transfer_command(self):
        for extra in ['\nrole = owner','\nпереведи = 1000','\ncontract_id = 4','\nсчёт -1 = 1','\nсчёт 2147483648 = 1']:
            with self.assertRaises(SettlementError):
                parse_input(ALLOCATION+extra,'allocation')

    def test_decimal_precision_limits_and_nonfinite_values(self):
        self.assertEqual(amount('20 000,01'),D('20000.01'))
        self.assertEqual(amount('0',zero=True),D('0.00'))
        for value in ['NaN','Infinity','-1','0','1.001','10000000000000000',True,0.1]:
            with self.subTest(value=value):
                with self.assertRaises(SettlementError):amount(value)

    def test_positive_refund_requires_a_bank_operation_and_past_or_current_date(self):
        for text in [REFUND.replace('операция = test-refund-001\n',''),REFUND.replace('19.11.2026','20.11.2026'),
                     REFUND.replace('19.11.2026','31.11.2026'),REFUND.replace('test-refund-001','not a bank id')]:
            with self.assertRaises(SettlementError):
                parse_input(text,'refund',today=TODAY)

    def test_refund_cannot_exceed_allocation_unallocated_money_or_remaining_gross(self):
        data=parse_input(REFUND,'refund',today=TODAY)
        self.assertEqual(validate_refund(data,D('5000'),{'8':D('10000')},date(2026,11,1),D('35000'),D('0')),D('15000'))
        for excess,allocations,already in [(D('4999'),{'8':D('10000')},D('0')),
            (D('5000'),{'8':D('9999')},D('0')),(D('5000'),{'8':D('10000')},D('25000'))]:
            with self.assertRaises(SettlementError):
                validate_refund(data,excess,allocations,date(2026,11,1),D('35000'),already)

    def test_refund_date_cannot_precede_original_receipt(self):
        data=parse_input(REFUND,'refund',today=TODAY)
        for day in (None,date(2026,11,20)):
            with self.assertRaises(SettlementError):
                validate_refund(data,D('5000'),{'8':D('10000')},day,D('35000'),D('0'))

    def test_refund_of_unallocated_money_needs_no_artificial_invoice(self):
        data=parse_input('операция = REF-2\nдата = 19.11.2026\nпереплата = 5000\nоснование = Возврат незачтённого остатка','refund',today=TODAY)
        self.assertEqual(validate_refund(data,D('5000'),{},date(2026,11,1),D('5000'),D('0')),D('5000'))
        with self.assertRaises(SettlementError):
            parse_input('операция = REF-2\nдата = 19.11.2026\nпереплата = 0\nоснование = Проверено','refund',today=TODAY)

    def test_confirmation_binds_each_field_and_does_not_modify_input(self):
        data=parse_input(ALLOCATION,'allocation'); original=deepcopy(data)
        token=signature(data)
        self.assertEqual(signature(deepcopy(data)),token)
        data['lines']['4']='19999.99'
        self.assertNotEqual(signature(data),token)
        self.assertEqual(original['lines']['4'],'20000.00')

    def test_legacy_history_is_reconstructed_only_when_fully_balanced(self):
        details={'allocations':[{'obligation_id':4,'amount':'20000'},{'obligation_id':5,'amount':'10000'}],'excess':'5000'}
        self.assertEqual(legacy_allocations(D('35000'),details),[(4,D('20000')),(5,D('10000'))])
        for bad in [{},dict(details,excess='0'),dict(details,allocations=[{'obligation_id':4,'amount':'20000'},{'obligation_id':4,'amount':'10000'}]),
                    dict(details,allocations=[{'obligation_id':True,'amount':'35000'}]),dict(details,excess='NaN')]:
            with self.assertRaises(SettlementError):legacy_allocations(D('35000'),bad)

    def test_cent_level_distribution_and_refund_conservation(self):
        for cents in range(1,100):
            total=D(cents)/100
            data=parse_input(f'счёт 4 = {total}\nостаток = 0\nоснование = Сверено по выписке','allocation')
            self.assertEqual(validate_allocation(data,total,{'4':total}),total)
            refund=parse_input(f'операция = REF-{cents}\nдата = 19.11.2026\nзачёт 8 = {total}\nоснование = Возврат выполнен','refund',today=TODAY)
            self.assertEqual(validate_refund(refund,D(0),{'8':total},date(2026,11,1),total,D(0)),total)
