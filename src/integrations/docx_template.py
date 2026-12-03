"""Literal DOCX package rendering that preserves tables, drawings and run styles."""
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, W, paragraph_text, replace_text, _serialize

PLACEHOLDER = re.compile(r"{{\s*([a-zA-Z0-9_.]+)\s*}}")


def render_docx_package(template: Path, output: Path, values: dict[str, str]) -> Path:
    if template.resolve() == output.resolve():
        raise ContractInputError("Нельзя перезаписывать шаблон результатом.")
    missing, changes = set(), {}
    with ZipFile(template) as archive:
        for name in archive.namelist():
            if not (name == "word/document.xml" or re.fullmatch(r"word/(?:header|footer)\d+\.xml", name)):
                continue
            original = archive.read(name)
            root = ET.fromstring(original)
            adapt_parties = "seo.client_preamble" in values and "seo.executor_preamble" in values
            if adapt_parties:
                from src.integrations.seo_parties import adapt_seo_party_fields
                adapt_seo_party_fields(root)
            adapt_geo = "geo.client_preamble" in values and "geo.executor_preamble" in values
            if adapt_geo:
                from src.integrations.seo_parties import adapt_geo_party_fields
                adapt_geo_party_fields(root)
            prepared_form = any(key.startswith(("geo.", "seo.", "crm.", "direct.", "site.")) for key in values)
            if prepared_form:
                from src.integrations.document_layout import tidy_contract_template
                tidy_contract_template(root, values)
            changed = adapt_parties or adapt_geo or prepared_form
            for paragraph in root.findall(".//w:p", NS):
                # Replace each distinct literal only once; never reinterpret a
                # replacement value as a template instruction.
                matches = list(PLACEHOLDER.finditer(paragraph_text(paragraph)))
                # Use temporary tokens to prevent recursive substitutions when
                # a user value contains another valid-looking placeholder.
                replacements = {}
                for index, match in enumerate(matches):
                    key = match[1]
                    value = values.get(key)
                    if not isinstance(value, str) or not value.strip():
                        missing.add(key)
                        continue
                    replacements[match[0]] = value
                tokens = {}
                for index, (literal, value) in enumerate(replacements.items()):
                    token = f"\ufff0{index}\ufff1"
                    while token in paragraph_text(paragraph) or any(token in item for item in values.values() if isinstance(item, str)):
                        token += "_"
                    replace_text(paragraph, literal, token)
                    tokens[token] = value
                for token, value in tokens.items():
                    replace_text(paragraph, token, value)
                changed = changed or bool(replacements)
            if changed:
                # Word needs explicit break elements for a multiline value.
                for run in root.findall(".//w:r", NS):
                    for node in list(run):
                        if node.tag != f"{{{W}}}t" or "\n" not in (node.text or ""):
                            continue
                        index = list(run).index(node)
                        run.remove(node)
                        for offset, line in enumerate(node.text.split("\n")):
                            if offset:
                                run.insert(index, ET.Element(f"{{{W}}}br")); index += 1
                            text = ET.Element(f"{{{W}}}t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
                            text.text = line
                            run.insert(index, text); index += 1
                changes[name] = _serialize(root, original)
        if missing:
            raise ContractInputError("Заполните обязательные поля шаблона: " + ", ".join(sorted(missing)))
        output.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as target:
            for name in archive.namelist():
                target.writestr(name, changes.get(name, archive.read(name)))
    return output
