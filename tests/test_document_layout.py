from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from src.integrations.docx_template import render_docx_package
from src.integrations.template_import import NS, paragraph_text
from tests.test_crm_template import values as crm_values
from src.integrations.contract_templates import template_path


class DocumentLayoutTests(unittest.TestCase):
    def test_generated_crm_has_no_double_date_full_stops_and_keeps_requisites_together(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'contract.docx'
            render_docx_package(template_path('crm'), output, crm_values())
            with ZipFile(output) as archive:
                root = ET.fromstring(archive.read('word/document.xml'))
            text = '\n'.join(paragraph_text(p) for p in root.findall('.//w:p', NS))
            self.assertNotIn('г..', text)
            self.assertNotIn('работе..', text)
            tables = root.findall('.//w:tbl', NS)
            for table in (tables[0], tables[2]):
                rows = table.findall('w:tr', NS)
                for row in rows:
                    self.assertIsNotNone(row.find('w:trPr/w:cantSplit', NS))
                    for p in row.findall('.//w:p', NS):
                        self.assertIsNotNone(p.find('w:pPr/w:keepLines', NS))
                for p in rows[0].findall('.//w:p', NS):
                    self.assertIsNotNone(p.find('w:pPr/w:keepNext', NS))
                for cell in rows[-1].findall('w:tc', NS):
                    last = cell.findall('.//w:p', NS)[-1]
                    self.assertIsNone(last.find('w:pPr/w:keepNext', NS))
            # The multi-page work table must remain free to paginate.
            self.assertIsNone(tables[1].find('w:tr/w:trPr/w:cantSplit', NS))

    def test_fix_does_not_edit_inserted_text_or_ellipsis(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / 'template.docx', Path(directory) / 'output.docx'
            with ZipFile(source, 'w') as archive:
                archive.writestr('word/document.xml', '<w:document xmlns:w="' + NS['w'] + '"><w:body><w:p><w:r><w:t>г.. ... {{ crm.city }} {{ contract.end_date_long }}.</w:t></w:r></w:p></w:body></w:document>')
            render_docx_package(source, output, {'crm.city': 'Введено.. буквально', 'contract.end_date_long': '«31» декабря 2026 г.'})
            with ZipFile(output) as archive:
                root = ET.fromstring(archive.read('word/document.xml'))
            text = paragraph_text(root.find('.//w:p', NS))
            self.assertEqual(text, 'г. ... Введено.. буквально «31» декабря 2026 г.')
