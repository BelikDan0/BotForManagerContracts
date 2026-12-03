from copy import deepcopy
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.addenda import (AddendumError, apply_changes, effective_clause_sources,
    addendum_guide, numbered_clauses, parse_addendum, render_addendum_docx, signature, validate_stage_date)

BASE = 'дата = 16.11.2026\nвступает = 01.12.2026\nпункт 3.1 = Новая стоимость 70000 рублей.'


class AddendumGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.before = {'contract':{'total_amount':'55000.00'},'customer':{},
            'services':{'4':{'name':'Synthetic CRM','amount':'55000.00'}},
            'stages':{'5':{'stage_name':'Synthetic period','amount_due':'55000.00',
                'due_date':None,'due_event':'agreement_signed','due_offset_days':3,'due_day_type':'working'}}}

    def test_guide_uses_selected_contract_ids_without_suggesting_a_price_increase(self):
        guide = '\n\n'.join(addendum_guide(self.before,date(2026,11,16)))
        self.assertIn('услуга 4 =',guide)
        self.assertIn('этап 5 =',guide)
        for old_sample in ('услуга 12 =','этап 34 =','70000','пункт 3.1 ='):
            self.assertNotIn(old_sample,guide)
        self.assertIn('«Окончание»',guide)
        self.assertIn('заменит привязку к событию',guide)

    def test_single_date_error_identifies_missing_fields_and_requires_one_message(self):
        with self.assertRaises(AddendumError) as error:
            parse_addendum('вступает = 20.11.2026')
        message = str(error.exception)
        self.assertIn('дата документа',message)
        self.assertIn('новая редакция пункта',message)
        self.assertIn('одним сообщением',message)

    def test_wrong_service_and_stage_ids_report_only_this_contracts_available_ids(self):
        changes = parse_addendum(BASE+'\nсумма = 70000\nуслуга 12 = 70000\nэтап 34 = 01.12.2026 | 70000')
        with self.assertRaisesRegex(AddendumError,'Доступные ID услуг: 4'):
            apply_changes(self.before,changes)
        changes['services'] = {'4':'70000.00'}
        with self.assertRaisesRegex(AddendumError,'Доступные ID этапов: 5'):
            apply_changes(self.before,changes)

    def test_term_extension_does_not_change_price_or_schedule(self):
        changes = parse_addendum('дата = 16.11.2026\nвступает = 20.11.2026\n'
            'пункт 4.1 = Договор действует до 31 декабря 2026 года.\nокончание = 31.12.2026')
        after = apply_changes(self.before,changes)
        self.assertEqual(after['contract']['total_amount'],'55000.00')
        self.assertEqual(after['stages'],self.before['stages'])
        self.assertEqual(after['services'],self.before['services'])

    def test_explicit_calendar_replacement_can_resolve_event_but_not_rewrite_a_past_due_date(self):
        validate_stage_date(self.before['stages']['5'],'2026-12-01')
        changes = parse_addendum(BASE+'\nсумма = 70000\nуслуга 4 = 70000\nэтап 5 = 01.12.2026 | 70000')
        after = apply_changes(self.before,changes)
        self.assertEqual(after['stages']['5']['due_date'],'2026-12-01')
        self.assertIsNone(after['stages']['5']['due_event'])
        self.assertEqual(self.before['stages']['5']['due_event'],'agreement_signed')
        with self.assertRaises(AddendumError):
            validate_stage_date({'due_date':'2026-11-01','due_event':'agreement_signed'},'2026-12-01')
        with self.assertRaises(AddendumError):
            validate_stage_date({'due_date':None,'due_event':None},'2026-12-01')


class AddendumInputTests(unittest.TestCase):
    def test_clause_only_edit_and_explicit_price_schedule(self):
        self.assertEqual(parse_addendum(BASE)['contract'],{})
        data = parse_addendum(BASE+'\nсумма = 70000\nуслуга 12 = 70000\nэтап 34 = 01.12.2026 | 70000')
        self.assertEqual(data['contract']['total_amount'],'70000.00')
        self.assertEqual(data['services'],{'12':'70000.00'})
        self.assertEqual(data['stages']['34']['due_date'],'2026-12-01')

    def test_invalid_dates_duplicates_hidden_prices_and_unknown_keys(self):
        for text in [BASE+'\nсумма = 70000',BASE+'\nуслуга 12 = 70000',BASE+'\nпункт 3.1 = Дубликат',
                     BASE+'\nпункт 3 = Пересечение',BASE+'\nrole = owner',BASE.replace('01.12.2026','01.11.2026'),
                     BASE.replace('16.11.2026','31.11.2026'),BASE+'\nэтап 34 = 30.11.2026 | 70000',
                     BASE+'\nуслуга 12 = NaN',BASE+'\nуслуга 12 = 1.001',BASE+'\nбик = 123']:
            with self.subTest(text=text):
                with self.assertRaises(AddendumError):
                    parse_addendum(text)

    def test_customer_and_executor_changes_do_not_change_inn_identity(self):
        data = parse_addendum(BASE+'\nадрес = Новый адрес\nисполнитель = 45\nбик = 123456789\nсчёт = 12345678901234567890')
        self.assertEqual(data['contract']['executor_legal_entity_id'],45)
        self.assertEqual(data['bank']['bik'],'123456789')
        with self.assertRaises(AddendumError):
            parse_addendum(BASE+'\nинн = 1234567890')

    def test_new_stages_and_period_validation(self):
        data = parse_addendum(BASE+'\nновый этап = Этап 1 | 05.12.2026 | 10 | 01.12.2026 | 31.12.2026\nновый этап = Этап 2 | 05.01.2027 | 20 | 01.01.2027 | 31.01.2027')
        self.assertEqual(len(data['new_stages']),2)
        with self.assertRaises(AddendumError):
            parse_addendum(BASE+'\nновый этап = Этап | 01.12.2026 | 10 | 31.12.2026 | 01.12.2026')

    def test_snapshots_preserve_history_and_cannot_change_other_contract_stage(self):
        before = {'contract':{'total_amount':'60000.00'},'customer':{'bank_details':{'bank_name':'Старый банк'}},
                  'services':{'12':{'amount':'60000.00'}},'stages':{'34':{'amount_due':'60000.00'}}}
        saved = deepcopy(before)
        changes = parse_addendum(BASE+'\nсумма = 70000\nуслуга 12 = 70000\nэтап 34 = 01.12.2026 | 70000')
        after = apply_changes(before,changes)
        self.assertEqual(before,saved)
        self.assertEqual(after['contract']['total_amount'],'70000.00')
        changes['stages'] = {'999':{'amount_due':'1'}}
        with self.assertRaises(AddendumError):
            apply_changes(before,changes)

    def test_price_sum_cannot_silently_disagree_with_services(self):
        before = {'contract':{'total_amount':'60000.00'},'customer':{},'services':{'12':{'amount':'60000.00'}},'stages':{'34':{}}}
        data = parse_addendum(BASE+'\nсумма = 70000\nуслуга 12 = 65000\nэтап 34 = 01.12.2026 | 70000')
        with self.assertRaises(AddendumError):
            apply_changes(before,data)


class AddendumSourcesTests(unittest.TestCase):
    text = 'Договор\n3.1 Стоимость 60000 рублей.\n3.2 Оплата аванса.\n4.1 Срок договора — год.'

    def test_new_clause_replaces_old_without_erasing_unchanged_clauses(self):
        amendment = {'number':'ДС-1-1','changes':{'clauses':{'3.1':'Стоимость 70000 рублей.'}}}
        result = effective_clause_sources(self.text,[amendment])
        self.assertNotIn('60000','\n'.join(text for text,_ in result.values()))
        self.assertIn('70000',result['3.1'][0])
        self.assertIs(result['3.1'][1],amendment)
        self.assertIsNone(result['3.2'][1])

    def test_latest_signed_clause_wins_and_partial_edits_keep_previous_edits(self):
        first = {'changes':{'clauses':{'3.1':'70000 рублей.','3.2':'Аванс 40 процентов.'}}}
        second = {'changes':{'clauses':{'3.1':'80000 рублей.'}}}
        result = effective_clause_sources(self.text,[first,second])
        self.assertIn('80000',result['3.1'][0])
        self.assertIn('40 процентов',result['3.2'][0])
        self.assertIs(result['3.1'][1],second)

    def test_ambiguous_numbering_refuses_to_guess(self):
        with self.assertRaises(AddendumError):
            numbered_clauses('3.1 Услуги\n3.1 Приложение')

    def test_repeated_root_headings_do_not_hide_unique_contract_clauses(self):
        text = '1. Предмет\n1.1 Услуги\n3. Оплата\n3.1 Цена 60000\n1. Приложение\n1. Дополнительный список'
        result = effective_clause_sources(text,[{'changes':{'clauses':{'3.1':'Новая цена 70000'}}}])
        self.assertIn('70000',result['3.1'][0])
        self.assertNotIn('Приложение',result['1.1'][0])

    def test_ambiguous_annex_clause_cannot_be_used_but_unique_clauses_can(self):
        text = '3.1 Цена\n4.1 Основной текст\n5.1 Уникальное условие\n4.1 Приложение'
        result = effective_clause_sources(text,[{'changes':{'clauses':{'3.1':'Новая цена'}}}])
        self.assertNotIn('4.1',result)
        self.assertIn('5.1',result)
        with self.assertRaises(AddendumError):
            effective_clause_sources(text,[{'changes':{'clauses':{'4.1':'Нельзя угадывать'}}}])

    def test_replacing_parent_suppresses_old_children(self):
        result = effective_clause_sources('3.1 Цена\n3.1.1 Старая скидка\n4.1 Срок',[
            {'changes':{'clauses':{'3.1':'Новая цена'}}}])
        self.assertNotIn('3.1.1',result)

    def test_docx_escapes_input_and_retains_clause_source_and_date(self):
        snapshot = {'number':'ДС-1-1','contract_number':'TEST','agreement_date':'2026-11-01','currency':'RUB',
            'before':{'customer':{'legal_entity_name':'Synthetic <customer>','inn':'0000000000'}},
            'executor':{'name':'Synthetic executor','inn':'1111111111'},'changes':parse_addendum(BASE)}
        with TemporaryDirectory() as temp:
            path = render_addendum_docx(snapshot,Path(temp)/'test.docx')
            with ZipFile(path) as archive:
                root = ET.fromstring(archive.read('word/document.xml'))
                text = ' '.join(root.itertext())
            self.assertIn('Synthetic <customer>',text)
            self.assertIn('Пункт 3.1 изложить',text)
            self.assertIn('2026-12-01',text)
            self.assertNotIn('60000',text)
        self.assertEqual(signature(snapshot),signature(deepcopy(snapshot)))
