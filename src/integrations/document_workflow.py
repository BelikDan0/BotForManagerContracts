"""Immutable approval snapshots and conservative document comparison.

Text matches never prove the existence or authenticity of a signature.
"""
from datetime import date, datetime
from decimal import Decimal
from difflib import SequenceMatcher
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from .contract_terms import ContractInputError

CREATION_FIELDS = ("request_id", "customer", "executor", "brand_id", "new_brand", "direction", "terms",
                   "template_signature", "template_kind", "template_details", "explicit_payment_schedule",
                   "assigned_sales_telegram_id")
DISPLAY_FIELDS = ("brand_name", "terms_text", "template_details_text", "template_profile", "brand_locked", "assigned_sales_name")


def snapshot(data):
    required = {"request_id", "customer", "executor", "direction", "terms", "template_signature"}
    if not isinstance(data, dict) or required - data.keys():
        raise ContractInputError("Анкета не заполнена. Продолжите её перед отправкой.")
    result = {key: data.get(key) for key in CREATION_FIELDS + DISPLAY_FIELDS}
    text = json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if len(text.encode()) > 256 * 1024:
        raise ContractInputError("Анкета слишком большая.")
    return json.loads(text)


def payload_digest(data):
    body = {key: data.get(key) for key in CREATION_FIELDS}
    return sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode()).hexdigest()


def signed_day(text, *, today=None):
    try:
        value = datetime.strptime(text.strip(), "%d.%m.%Y").date()
    except (ValueError, AttributeError):
        raise ContractInputError("Дата подписания: ДД.ММ.ГГГГ, например 15.11.2026.") from None
    if value > (today or datetime.now(ZoneInfo("Europe/Moscow")).date()) or value.year < 2000:
        raise ContractInputError("Дата подписания должна быть с 2000 года и не позднее сегодняшнего дня.")
    return value


def file_hash(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def checked_path(root, stored):
    path = Path(stored).resolve()
    if not path.is_relative_to(Path(root).resolve()) or not path.is_file() or path.suffix.lower() not in {".pdf", ".docx"}:
        raise ContractInputError("Файл документа недоступен.")
    return path


def document_references(root, *, docx_path=None, pdf_path=None):
    """Keep available original formats separate; never compare PDF to Word by default."""
    references = {}
    root = Path(root).resolve()
    for kind, stored in (("docx", docx_path), ("pdf", pdf_path)):
        if not stored:
            continue
        path = Path(stored).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != "." + kind:
            raise ContractInputError("Некорректный путь исходного документа.")
        if path.is_file():
            references[kind] = path
    if not references:
        raise ContractInputError("Исходные файлы договора недоступны.")
    return references


def comparison_reference(references, suffix):
    kind = suffix.lower().lstrip(".")
    selected = kind if kind in references else ("docx" if "docx" in references else "pdf")
    return selected, references[selected]


def normalize_document_text(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(character for character in text if unicodedata.category(character) != "Cf")
    return " ".join(text.split())


def extract_document_text(path, *, max_bytes=10 * 1024 * 1024, max_pages=30, max_chars=100000):
    """No OCR or LLM; an image-only PDF returns empty text for manual review."""
    path = Path(path)
    if not 0 < path.stat().st_size <= max_bytes:
        raise ContractInputError("Файл пуст или превышает допустимый размер.")
    try:
        if path.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(path)
            if reader.is_encrypted:
                raise ContractInputError("PDF защищён паролем.")
            if len(reader.pages) > max_pages:
                raise ContractInputError("В PDF слишком много страниц.")
            parts = []
            size = 0
            for page in reader.pages:
                text = page.extract_text() or ""
                size += len(text)
                if size > max_chars:
                    raise ContractInputError("В документе слишком много текста.")
                parts.append(text)
        elif path.suffix.lower() == ".docx":
            from docx import Document
            from docx.table import Table
            with ZipFile(path) as archive:
                if sum(item.file_size for item in archive.infolist()) > 50 * 1024 * 1024:
                    raise ContractInputError("Превышен размер распакованного DOCX.")
            document = Document(path)
            def lines(container):
                for block in container.iter_inner_content():
                    if isinstance(block, Table):
                        for row in block.rows:
                            cells, seen = [], set()
                            for cell in row.cells:
                                if cell._tc not in seen:
                                    seen.add(cell._tc)
                                    cells.append(" / ".join(lines(cell)))
                            yield " | ".join(cells)
                    else:
                        yield block.text
            parts = list(lines(document))
            for section in document.sections:
                parts += list(lines(section.header)) + list(lines(section.footer))
        else:
            raise ContractInputError("Пришлите PDF или DOCX.")
        result = "\n".join(parts).strip()
        if len(result) > max_chars:
            raise ContractInputError("В документе слишком много текста.")
        return result
    except ContractInputError:
        raise
    except Exception:
        raise ContractInputError("Не удалось прочитать документ. Проверьте формат и целостность файла.") from None


def _contains(text, token, *, numeric=False):
    token = normalize_document_text(str(token or ""))
    text = normalize_document_text(text)
    if not token:
        return False
    boundary = r"\d" if numeric else r"\w"
    pattern = r"(?<!" + boundary + ")" + r"\s*".join(re.escape(char) for char in token if not char.isspace()) + r"(?!" + boundary + ")"
    return bool(re.search(pattern, text, re.I))


def compare_document(text, reference_text, *, number, customer_inn, executor_inn, amount,
                     customer_snapshot=None, executor_snapshot=None):
    warnings, matched = [], []
    if not text.strip():
        return {"text_available": False, "matched": [], "warnings": ["Нет текстового слоя: требуется ручная сверка всего документа."],
                "similarity": None, "signature_verified": False}
    for label, token, numeric in (("Номер договора", number, False), ("ИНН заказчика", customer_inn, True),
                                   ("ИНН исполнителя", executor_inn, True)):
        if _contains(text, token, numeric=numeric):
            matched.append(label)
        else:
            warnings.append(label + ": не найдено ожидаемое значение")
    for party_name, party in (("заказчика", customer_snapshot), ("исполнителя", executor_snapshot)):
        bank = (party or {}).get("bank_details") or {}
        for field, title in (("account", "Расчётный счёт"),
                             ("correspondent_account", "Корреспондентский счёт"), ("bik", "БИК")):
            expected = bank.get(field)
            if not expected:
                continue
            label = title + " " + party_name
            if _contains(text, expected, numeric=True):
                matched.append(label)
            else:
                warnings.append(label + ": не найдено ожидаемое значение в извлечённом тексте; проверьте файл вручную")
    money = format(Decimal(amount), ".2f")
    pattern = r"(?<!\d)" + r"[ \u00a0\u202f]*".join(re.escape(c) for c in money.split(".")[0]) + r"[.,]" + money.split(".")[1] + r"(?!\d)"
    if re.search(pattern, normalize_document_text(text)):
        matched.append("Сумма")
    else:
        warnings.append("Сумма: не найдено ожидаемое значение")
    reference_normalized, actual_normalized = normalize_document_text(reference_text), normalize_document_text(text)
    similarity = round(100 * SequenceMatcher(None, reference_normalized, actual_normalized).ratio()) if reference_text else None
    if similarity is None:
        warnings.append("Исходный текст недоступен для сравнения условий.")
    elif reference_normalized != actual_normalized:
        # A one-digit change in a long document can round to 100% similarity.
        # Percentage is diagnostic only; it must never hide changed conditions.
        warnings.append("Текст отличается от согласованного черновика: обнаружены различия в извлечённом тексте. Проверьте документ вручную.")
    return {"text_available": True, "matched": matched, "warnings": warnings, "similarity": similarity, "signature_verified": False}
