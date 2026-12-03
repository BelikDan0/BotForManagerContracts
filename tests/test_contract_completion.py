"""Completion cannot turn unpaid or unsigned service periods into a closed contract."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
import unittest

from src.integrations.contract_completion import completion_check,completion_token


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.contract=Row(id=1,version=1,status='signed',currency='RUB',start_date=date(2026,1,1),end_date=date(2026,1,31))
        self.rows=[Row(id=1,period_start=date(2026,1,1),period_end=date(2026,1,31),due_date=date(2026,1,10),
            amount_due=D('30.00'),amount_paid=D('30.00'),currency='RUB'),
            Row(id=2,period_start=date(2026,1,1),period_end=date(2026,1,31),due_date=date(2026,1,31),
            amount_due=D('70.00'),amount_paid=D('70.00'),currency='RUB')]
        self.docs=[Row(id=10,period_start=date(2026,1,1),status='signed',amount=D('100.00'),snapshot_json={
            'contract_version':1,'period_end':'2026-01-31','obligation_ids':[1,2]})]
        self.subs=[Row(id=20,document_id=10,status='accepted',file_sha256='a'*64)]

    def check(self):return completion_check(self.contract,self.rows,self.docs,self.subs)

    def test_all_periods_signed_and_paid_ready(self):
        issues,evidence=self.check()
        self.assertEqual(issues,[])
        self.assertEqual(evidence['documents'][0]['submission_id'],20)
        self.assertEqual(evidence['documents'][0]['amount'],'100.00')

    def test_debt_blocks_even_after_signed_act(self):
        self.rows[1].amount_paid=D('40')
        self.assertIn('Осталось оплатить по графику: 30.00 ₽.',self.check()[0])

    def test_overpayment_of_one_stage_cannot_hide_debt_of_another(self):
        self.rows[0].amount_paid=D('100');self.rows[1].amount_paid=D('0')
        self.assertIn('Осталось оплатить по графику: 70.00 ₽.',self.check()[0])

    def test_full_payment_without_signed_copy_blocks(self):
        self.subs=[];self.docs[0].status='prepared'
        self.assertTrue(self.check()[0])

    def test_legacy_signed_flag_without_accepted_submission_blocks(self):
        self.subs=[]
        self.assertTrue(self.check()[0])

    def test_pending_and_rejected_files_do_not_count(self):
        for state in ('pending','rejected'):
            self.subs[0].status=state
            self.assertTrue(self.check()[0])

    def test_missing_period_blocks(self):
        self.docs=[];self.subs=[]
        self.assertTrue(self.check()[0])

    def test_no_schedule_cannot_vacuously_close(self):
        self.rows=[];self.docs=[];self.subs=[]
        self.assertTrue(self.check()[0])

    def test_changed_amount_needs_reconciliation(self):
        self.rows[0].amount_due=D('40');self.rows[0].amount_paid=D('40')
        self.assertTrue(self.check()[0])

    def test_changed_period_needs_reconciliation(self):
        self.docs[0].snapshot_json['period_end']='2026-01-30'
        self.assertTrue(self.check()[0])

    def test_changed_contract_version_blocks(self):
        self.contract.version=2
        self.assertTrue(self.check()[0])

    def test_changed_obligation_ids_blocks_even_same_amount(self):
        self.rows[0].id=3
        self.assertTrue(self.check()[0])

    def test_unsigned_contract_blocks(self):
        self.contract.status='draft'
        self.assertTrue(self.check()[0])

    def test_two_documents_for_period_require_reconciliation(self):
        other=deepcopy(self.docs[0]);other.id=11;self.docs.append(other)
        self.assertTrue(self.check()[0])

    def test_cancelled_document_is_not_accepted(self):
        self.docs[0].status='cancelled'
        self.assertTrue(self.check()[0])

    def test_document_outside_current_schedule_blocks(self):
        other=deepcopy(self.docs[0]);other.period_start=date(2025,12,1);self.docs.append(other)
        self.assertTrue(self.check()[0])

    def test_negative_payment_blocks(self):
        self.rows[0].amount_paid=D('-1')
        self.assertTrue(self.check()[0])

    def test_zero_accrual_requires_reconciliation(self):
        self.rows[0].amount_due=D('0');self.docs[0].amount=D('70')
        self.assertTrue(self.check()[0])

    def test_old_confirmation_invalidated_by_payment_change(self):
        old=completion_token(self.check()[1]);self.rows[0].amount_paid+=D('1')
        self.assertNotEqual(completion_token(self.check()[1]),old)

    def test_old_confirmation_invalidated_by_signed_file_change(self):
        old=completion_token(self.check()[1]);self.subs[0].file_sha256='b'*64
        self.assertNotEqual(completion_token(self.check()[1]),old)

    def test_token_stable_for_reordered_obligations(self):
        old=completion_token(self.check()[1]);self.rows.reverse()
        self.assertEqual(completion_token(self.check()[1]),old)

    def test_check_never_modifies_money_or_status(self):
        before=deepcopy((self.rows,self.docs,self.subs))
        self.check()
        self.assertEqual((self.rows,self.docs,self.subs),before)

    def test_all_service_periods_required(self):
        self.contract.end_date=date(2026,2,28)
        extra=deepcopy(self.rows[0]);extra.id=3;extra.period_start=date(2026,2,1);extra.period_end=date(2026,2,28)
        self.rows.append(extra)
        self.assertTrue(any('01.02.2026' in text for text in self.check()[0]))
