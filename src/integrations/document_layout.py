"""Small layout and punctuation fixes for the prepared contract forms."""
import re
from xml.etree import ElementTree as ET

from src.integrations.template_import import NS, W, paragraph_text, replace_text


def _on(parent, name):
    node = parent.find('w:' + name, NS)
    if node is None:
        node = ET.SubElement(parent, f'{{{W}}}{name}')
    node.attrib.pop(f'{{{W}}}val', None)


def tidy_contract_template(root, values):
    for paragraph in root.findall('.//w:p', NS):
        # Date values include the abbreviation's period; don't add a second one.
        for match in re.finditer(r'({{\s*(contract\.(?:start_date_long|end_date_long|date_long))\s*}})\.', paragraph_text(paragraph)):
            if values.get(match[2], '').endswith('.'):
                replace_text(paragraph, match[0], match[1])
        # Correct the source form's accidental double full stops, not ellipses.
        for match in re.finditer(r'(^|[^.])\.\.($|[^.])', paragraph_text(paragraph)):
            replace_text(paragraph, match[0], match[1] + '.' + match[2])
    for table in root.findall('.//w:tbl', NS):
        content = '\n'.join(paragraph_text(p) for p in table.findall('.//w:p', NS))
        if not any(marker in content for marker in ('.signer_name }}', '.account }}')):
            continue
        rows = table.findall('w:tr', NS)
        for index, row in enumerate(rows):
            properties = row.find('w:trPr', NS)
            if properties is None:
                properties = ET.Element(f'{{{W}}}trPr')
                row.insert(0, properties)
            _on(properties, 'cantSplit')
            for cell in row.findall('w:tc', NS):
                paragraphs = cell.findall('.//w:p', NS)
                for offset, paragraph in enumerate(paragraphs):
                    props = paragraph.find('w:pPr', NS)
                    if props is None:
                        props = ET.Element(f'{{{W}}}pPr')
                        paragraph.insert(0, props)
                    _on(props, 'keepLines')
                    if index < len(rows) - 1 or offset < len(paragraphs) - 1:
                        _on(props, 'keepNext')
                    else:
                        # Do not chain the last signature to the following annex.
                        for node in props.findall('w:keepNext', NS):
                            props.remove(node)
