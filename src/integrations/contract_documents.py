"""Produce explicit demo drafts, or fill an operator-provided DOCX template."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from src.integrations.contract_terms import ContractInputError


def demo_paragraphs(values: dict[str, str]) -> list[str]:
    result = [
        "УЧЕБНЫЙ ЧЕРНОВИК — ДЛЯ ПРОВЕРКИ",
        "Это проверка заполнения реквизитов, а не утверждённая форма договора. Не предназначено для подписания.",
        f"Договор № {values['contract.number']} от {values['contract.date']}",
        f"Направление: {values['terms.direction']}. Бренд: {values['brand.name']}",
        f"1.1. Услуги: {values['services.names']}",
        f"2.1. Сумма: {values['contract.total_amount']} RUB. Периодичность: {values['terms.billing_label']}",
        f"2.2. Порядок оплаты: {values['terms.payment_terms']}",
        f"3.1. Срок оказания услуг: {values['contract.start_date']} — {values['contract.end_date']}",
        "4.1. Иные коммерческие и юридические условия должны быть заданы утверждённым шаблоном агентства.",
    ]
    labels = {
        "name": "Юрлицо", "inn": "ИНН", "kpp": "КПП", "ogrn": "ОГРН",
        "address": "Адрес", "signer_name": "Подписант", "signer_position": "Должность",
        "signer_basis": "Основание полномочий", "phone": "Телефон", "email": "Email",
        "bank_name": "Банк", "account": "Расчётный счёт", "correspondent_account": "Корреспондентский счёт", "bik": "БИК",
    }
    for prefix, title in (("client", "Заказчик"), ("executor", "Исполнитель")):
        result.append(title)
        result.extend(f"{label}: {values.get(prefix + '.' + key) or 'Не указано'}" for key, label in labels.items())
    return result


def _demo_pdf(paragraphs: list[str], output: Path, font_path: str | None) -> None:
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    fonts = [Path(font_path)] if font_path else [
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    ]
    font = next((path for path in fonts if path.is_file()), None)
    if font is None:
        raise ContractInputError("Для PDF нужен шрифт с кириллицей. Укажите PDF_FONT_PATH к файлу Arial/DejaVuSans .ttf.")
    pdfmetrics.registerFont(TTFont("ContractDraft", str(font)))
    style = ParagraphStyle("ContractDraft", fontName="ContractDraft", fontSize=10, leading=14)
    story = []
    for paragraph in paragraphs:
        story.extend([Paragraph(escape(paragraph).replace("\n", "<br/>"), style), Spacer(1, 8)])
    SimpleDocTemplate(str(output), title="Учебный черновик договора").build(story)


def convert_docx_to_pdf(source: Path, executable: str | None = None) -> Path:
    """Keep original approved-template layout through LibreOffice, no shell."""
    executable = executable or shutil.which("soffice") or shutil.which("libreoffice")
    if not executable:
        for candidate in ("C:/Program Files/LibreOffice/program/soffice.exe", "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
            if Path(candidate).is_file():
                executable = candidate
                break
    if not executable:
        raise ContractInputError("Для PDF DOCX-шаблона установите LibreOffice или задайте LIBREOFFICE_PATH к soffice.")
    target = source.with_suffix(".pdf")
    with TemporaryDirectory(prefix="contract-pdf-") as profile:
        try:
            result = subprocess.run(
                [executable, f"-env:UserInstallation={Path(profile).as_uri()}", "--headless",
                 "--convert-to", "pdf:writer_pdf_Export", "--outdir", str(source.parent), str(source)],
                capture_output=True, timeout=90, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ContractInputError("Не удалось выполнить конвертацию PDF через LibreOffice.") from None
    if result.returncode or not target.is_file() or not target.read_bytes().startswith(b"%PDF-"):
        raise ContractInputError("LibreOffice не создал PDF. Проверьте установленную версию и шаблон.")
    return target


def generate_contract_files(
    values: dict[str, str], directory: Path, *, template: Path | None = None,
    font_path: str | None = None, libreoffice_path: str | None = None,
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    docx_path = directory / "draft.docx"
    if template is not None:
        if not template.is_file() or template.suffix.lower() != ".docx":
            raise ContractInputError("Не найден DOCX-шаблон из CONTRACT_TEMPLATE_PATH.")
        from src.integrations.docx_template import render_docx_package
        render_docx_package(template, docx_path, values)
        return docx_path, convert_docx_to_pdf(docx_path, libreoffice_path)
    from docx import Document
    paragraphs = demo_paragraphs(values)
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    document.save(docx_path)
    pdf_path = directory / "draft.pdf"
    _demo_pdf(paragraphs, pdf_path, font_path)
    return docx_path, pdf_path
