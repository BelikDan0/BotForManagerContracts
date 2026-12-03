from copy import deepcopy
from datetime import date
from decimal import Decimal
from hashlib import md5
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import importlib.util
from unittest.mock import Mock, patch

from src.integrations.contract_terms import ContractInputError
from src.integrations.document_workflow import (
    checked_path, compare_document, comparison_reference, document_references,
    extract_document_text, file_hash, normalize_document_text, payload_digest, signed_day, snapshot,
)
from src.integrations.google_drive import GoogleDriveService


class DocumentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.payload = dict(request_id="synthetic", customer={"inn": "0012345673"}, executor={"inn": "0098765432"},
                            direction="Chilly Pepper", terms={"amount": "60000.00"}, template_signature="synthetic-v1")

    def check(self, text, reference=None):
        return compare_document(text, reference if reference is not None else text,
            number="26-11/01", customer_inn="0012345673", executor_inn="0098765432", amount=Decimal("60000.00"))

    def test_snapshot_drops_conversation_data_and_is_immutable(self):
        data = {**self.payload, "nonce": "old", "prompt_id": 123, "file_id": "synthetic-upload"}
        saved = snapshot(data)
        data["customer"]["inn"] = "changed"
        self.assertEqual(saved["customer"]["inn"], "0012345673")
        for key in ("nonce", "prompt_id", "file_id"):
            self.assertNotIn(key, saved)

    def test_approval_fingerprint_changes_for_each_commercial_or_assignment_change(self):
        original = snapshot(self.payload)
        changes = {"terms": {"amount": "70000.00"}, "customer": {"inn": "0099999999"},
                   "executor": {"inn": "0088888888"}, "template_signature": "new-v2",
                   "assigned_sales_telegram_id": 999, "explicit_payment_schedule": [{"amount": "1.00"}]}
        for key, value in changes.items():
            updated = deepcopy(original)
            updated[key] = value
            self.assertNotEqual(payload_digest(original), payload_digest(updated), key)
        reverse = dict(reversed(list(original.items())))
        self.assertEqual(payload_digest(original), payload_digest(reverse))

    def test_matching_text_does_not_claim_that_a_signature_is_verified(self):
        result = self.check("Договор № 26-11/01. ИНН 0012345673, ИНН 0098765432. Цена 60 000,00 руб.")
        self.assertEqual(result["matched"], ["Номер договора", "ИНН заказчика", "ИНН исполнителя", "Сумма"])
        self.assertEqual(result["warnings"], [])
        self.assertFalse(result["signature_verified"])

    def test_no_text_requires_manual_review_without_inventing_results(self):
        result = self.check("", "Original text")
        self.assertFalse(result["text_available"])
        self.assertEqual(result["matched"], [])
        self.assertIsNone(result["similarity"])
        self.assertIn("ручная сверка", result["warnings"][0])

    def test_longer_inn_and_contract_number_do_not_count_as_exact_matches(self):
        result = self.check("Договор 26-11/010. ИНН 001234567312 и 009876543212. Цена 60000.00.")
        self.assertNotIn("ИНН заказчика", result["matched"])
        self.assertNotIn("ИНН исполнителя", result["matched"])
        self.assertNotIn("Номер договора", result["matched"])

    def test_inn_with_pdf_invisible_characters_and_line_breaks_is_found(self):
        text = "Договор 26-11/01. ИНН ００１\u200b２３４\u200e５６７３; 009\ufeff876\n5432. Цена 60 000,00."
        result = self.check(text)
        self.assertIn("ИНН заказчика", result["matched"])
        self.assertIn("ИНН исполнителя", result["matched"])

    def bank_check(self, bank_text):
        text = "Договор 26-11/01. ИНН 0012345673; 0098765432. Цена 60 000,00. " + bank_text
        return compare_document(text, text, number="26-11/01", customer_inn="0012345673",
            executor_inn="0098765432", amount=Decimal("60000.00"),
            customer_snapshot={"bank_details": {"account": "00000000000000000001", "bik": "000000001"}},
            executor_snapshot={"bank_details": {"account": "00000000000000000002"}})

    def test_bank_accounts_keep_leading_zeroes_and_tolerate_pdf_spacing(self):
        result = self.bank_check("Р/с 00000\u200b00000\n00000 00001; БИК 000\u200e000001; р/с 00000000000000000002.")
        self.assertIn("Расчётный счёт заказчика", result["matched"])
        self.assertIn("Расчётный счёт исполнителя", result["matched"])
        self.assertIn("БИК заказчика", result["matched"])
        self.assertEqual(result["warnings"], [])

    def test_changed_or_longer_bank_account_is_not_reported_as_matching(self):
        for text in ("00000000000000000009", "000000000000000000011"):
            with self.subTest(text=text):
                result = self.bank_check("Р/с " + text)
                self.assertNotIn("Расчётный счёт заказчика", result["matched"])
                self.assertTrue(any("Расчётный счёт заказчика" in item for item in result["warnings"]))

    def test_ocr_letter_is_not_silently_replaced_with_digit_in_inn(self):
        result = self.check("ИНН O012345673; 0098765432.")
        self.assertNotIn("ИНН заказчика", result["matched"])

    def test_changed_terms_are_flagged_even_with_matching_amount(self):
        reference = "Договор 26-11/01. ИНН 0012345673, 0098765432. 60000.00. Аванс за месяц."
        result = self.check(reference.replace("Аванс за месяц", "Оплата после завершения работ"), reference)
        self.assertIn("Сумма", result["matched"])
        self.assertTrue(any("Текст отличается" in warning for warning in result["warnings"]))
        self.assertFalse(result["signature_verified"])

    def test_small_date_change_in_long_document_is_not_hidden_by_similarity_percentage(self):
        reference = ("Договор 26-11/01. ИНН 0012345673, 0098765432. 60000.00. "
                     + "Согласованные условия оказания услуг. " * 500 + "Начало работ 01.12.2026.")
        result = self.check(reference.replace("01.12.2026", "02.12.2026"), reference)
        self.assertGreaterEqual(result["similarity"], 98)
        self.assertTrue(any("Текст отличается" in warning for warning in result["warnings"]))

    def test_spacing_and_pdf_typographic_characters_do_not_change_extracted_text(self):
        reference = "Договор 26-11/01. ИНН 0012345673, 0098765432. Цена 60 000,00. Условия оплаты."
        changed_layout = reference.replace(" ", "\u00a0\n").replace("Условия", "Ус\u00adло\u200bвия")
        self.assertEqual(normalize_document_text(reference), normalize_document_text(changed_layout))
        result = self.check(changed_layout, reference)
        self.assertFalse(any("Текст отличается" in warning for warning in result["warnings"]))

    def test_pdf_uses_original_pdf_even_when_word_text_has_a_different_order(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            docx, pdf = root / "draft.docx", root / "draft.pdf"
            docx.write_bytes(b"synthetic-word-package")
            pdf.write_bytes(b"synthetic-pdf-package")
            references = document_references(root, docx_path=docx, pdf_path=pdf)
            kind, selected = comparison_reference(references, ".pdf")
            self.assertEqual((kind, selected), ("pdf", pdf))
            uploaded = root / "uploaded.pdf"
            uploaded.write_bytes(pdf.read_bytes())
            self.assertEqual(file_hash(uploaded), file_hash(selected))
            self.assertNotEqual(file_hash(uploaded), file_hash(docx))
            self.assertEqual(comparison_reference(references, ".docx"), ("docx", docx))

    def test_missing_same_format_reference_falls_back_explicitly(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            docx = root / "draft.docx"
            docx.write_bytes(b"synthetic-word-package")
            references = document_references(root, docx_path=docx, pdf_path=root / "missing.pdf")
            self.assertEqual(comparison_reference(references, ".pdf"), ("docx", docx))

    def test_signature_date_rejects_future_and_bad_dates(self):
        self.assertEqual(signed_day("15.11.2026", today=date(2026, 11, 15)), date(2026, 11, 15))
        for value in ("16.11.2026", "31.02.2026", "15/11/2026", "15.11.1999"):
            with self.assertRaises(ContractInputError):
                signed_day(value, today=date(2026, 11, 15))

    def test_file_guard_rejects_traversal_and_fingerprint_detects_changes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inner = root / "private"
            inner.mkdir()
            original = inner / "signed.pdf"
            original.write_bytes(b"synthetic-file")
            outside = root / "outside.pdf"
            outside.write_bytes(b"synthetic-file")
            self.assertEqual(checked_path(inner, original), original)
            with self.assertRaises(ContractInputError):
                checked_path(inner, outside)
            link = inner / "link.pdf"
            link.symlink_to(outside)
            with self.assertRaises(ContractInputError):
                checked_path(inner, link)
            fingerprint = file_hash(original)
            original.write_bytes(b"changed-file")
            self.assertNotEqual(fingerprint, file_hash(original))


class DriveArchiveIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "signed.pdf"
        self.path.write_bytes(b"synthetic-signed-document")
        self.client = Mock()
        self.files = self.client.files.return_value
        self.service = GoogleDriveService(SimpleNamespace(google_drive_folder_id="synthetic-root"), client=self.client)
        self.service.ensure_contract_folder = Mock(return_value="contract-folder")
        self.service._ensure_folder = Mock(return_value="signed-folder")
        self.args = dict(key="signed:12", direction="Chilly Pepper", brand="Synthetic", legal_entity="Synthetic company", contract="SYN-1", signed=True)
        self.metadata = {"id": "existing-id", "size": str(self.path.stat().st_size),
                         "md5Checksum": md5(self.path.read_bytes(), usedforsecurity=False).hexdigest()}

    def test_existing_file_is_reused_even_after_folder_names_change(self):
        self.files.list.return_value.execute.return_value = {"files": [self.metadata]}
        self.assertEqual(self.service.archive_document_once(self.path, **self.args), "existing-id")
        args = {**self.args, "brand": "Renamed brand"}
        self.assertEqual(self.service.archive_document_once(self.path, **args), "existing-id")
        self.service.ensure_contract_folder.assert_not_called()
        self.files.create.assert_not_called()
        self.assertNotIn("in parents", self.files.list.call_args.kwargs["q"])

    def test_remote_file_with_wrong_checksum_is_not_overwritten(self):
        self.files.list.return_value.execute.return_value = {"files": [{**self.metadata, "md5Checksum": "wrong"}]}
        with self.assertRaisesRegex(ValueError, "отличается"):
            self.service.archive_document_once(self.path, **self.args)
        self.files.create.assert_not_called()

    def test_reserved_id_is_used_when_the_search_index_has_not_caught_up(self):
        from hashlib import sha256
        remote_key = sha256(("synthetic-root:" + self.args["key"]).encode()).hexdigest()
        self.files.get.return_value.execute.return_value = {**self.metadata,
            "appProperties": {"document_job_key": remote_key}, "trashed": False}
        result = self.service.archive_document_once(self.path, **self.args, reserved_id="existing-id")
        self.assertEqual(result, "existing-id")
        self.files.list.assert_not_called()
        self.files.create.assert_not_called()

    def test_lost_upload_reply_does_not_create_a_second_copy(self):
        class MissingFile(Exception):
            resp = SimpleNamespace(status=404)
        self.files.get.return_value.execute.side_effect = MissingFile()
        self.args["reserved_id"] = "synthetic-reserved-id"
        saved = []
        self.files.list.return_value.execute.side_effect = lambda: {"files": saved}
        def create():
            saved.append(self.metadata)
            raise TimeoutError("SYNTHETIC_LOST_REPLY")
        self.files.create.return_value.execute.side_effect = create
        with patch.dict("sys.modules", {"googleapiclient.http": SimpleNamespace(MediaFileUpload=Mock(return_value="media"))}):
            with self.assertRaises(TimeoutError):
                self.service.archive_document_once(self.path, **self.args)
        self.assertEqual(self.service.archive_document_once(self.path, **self.args), "existing-id")
        self.assertEqual(self.files.create.call_count, 1)
        self.assertEqual(self.files.create.call_args.kwargs["body"]["id"], "synthetic-reserved-id")


@unittest.skipUnless(importlib.util.find_spec("docx"), "python-docx is required")
class WordExtractionTests(unittest.TestCase):
    def test_paragraphs_and_tables_keep_their_document_order(self):
        from docx import Document
        with TemporaryDirectory() as folder:
            path = Path(folder) / "draft.docx"
            document = Document()
            document.add_paragraph("Начало договора")
            table = document.add_table(rows=1, cols=2)
            table.cell(0, 0).text = "Первая сторона"
            table.cell(0, 1).text = "Вторая сторона"
            document.add_paragraph("После таблицы")
            document.save(path)
            text = extract_document_text(path)
            self.assertLess(text.index("Начало договора"), text.index("Первая сторона"))
            self.assertLess(text.index("Вторая сторона"), text.index("После таблицы"))
