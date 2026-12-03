from docx import Document

from src.services.document_preparation import render_docx_template
from src.services.document_preparation import DocumentPreparationError
import pytest


def test_renderer_replaces_placeholder_split_across_word_runs(tmp_path) -> None:
    template = tmp_path / "template.docx"
    output = tmp_path / "rendered.docx"
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Договор {{ contract.")
    paragraph.add_run("number }}")
    document.save(template)

    render_docx_template(template, output, {"contract.number": "26-09/01"})

    rendered = Document(output)
    assert rendered.paragraphs[0].text == "Договор 26-09/01"


def test_renderer_keeps_surrounding_run_formatting_and_multiple_fields(tmp_path):
    template = tmp_path / "template.docx"
    output = tmp_path / "result.docx"
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Договор ").bold = True
    paragraph.add_run("{{ contract.")
    paragraph.add_run("number }} от {{ contract.date }}")
    paragraph.add_run(" — конец").italic = True
    document.save(template)
    render_docx_template(template, output, {"contract.number": "TEST-1", "contract.date": "13.11.2026"})
    result = Document(output).paragraphs[0]
    assert result.text == "Договор TEST-1 от 13.11.2026 — конец"
    assert result.runs[0].bold is True
    assert result.runs[-1].italic is True


def test_approved_template_refuses_empty_required_value(tmp_path):
    template = tmp_path / "template.docx"
    document = Document()
    document.add_paragraph("Подписант {{ client.signer_name }}")
    document.save(template)
    output = tmp_path / "result.docx"
    with pytest.raises(DocumentPreparationError):
        render_docx_template(template, output, {"client.signer_name": ""}, require_nonempty=True)
    assert not output.exists()
