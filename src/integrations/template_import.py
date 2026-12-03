"""Reproducibly parameterize the supplied GEO example, without an LLM.

Run: python -m src.integrations.template_import source.docx templates/geo.docx
Only the sanitized template is a repository asset; never commit the source.
"""
from copy import deepcopy
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.contract_terms import ContractInputError

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W}


def paragraph_text(paragraph) -> str:
    return "".join(node.text or "" for node in paragraph.findall(".//w:t", NS))


def replace_text(paragraph, old: str, new: str) -> None:
    """Replace literal spans backwards across XML text runs, preserving breaks."""
    text = paragraph_text(paragraph)
    for match in reversed(list(re.finditer(re.escape(old), text))):
        affected, offset = [], 0
        for node in paragraph.findall(".//w:t", NS):
            end = offset + len(node.text or "")
            if offset < match.end() and end > match.start():
                affected.append((node, offset))
            offset = end
        first, first_offset = affected[0]
        last, last_offset = affected[-1]
        prefix = (first.text or "")[:match.start() - first_offset]
        suffix = (last.text or "")[match.end() - last_offset:]
        first.text = prefix + new + (suffix if first is last else "")
        first.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        if first is not last:
            for node, _ in affected[1:-1]:
                node.text = ""
            last.text = suffix


def _replace_entire_paragraph(paragraph, value):
    properties = paragraph.find("w:pPr", NS)
    first_run = paragraph.find("w:r/w:rPr", NS)
    for child in list(paragraph):
        if child is not properties:
            paragraph.remove(child)
    run = ET.SubElement(paragraph, f"{{{W}}}r")
    if first_run is not None:
        run.append(deepcopy(first_run))
    ET.SubElement(run, f"{{{W}}}t").text = value


def _serialize(root, original: bytes) -> bytes:
    # Keep declarations referenced only by mc:Ignorable / Choice.Requires too.
    # The root may follow an XML declaration; inspect the entire root start tag.
    local_name = root.tag.rsplit("}", 1)[-1].encode()
    root_pattern = rb'<(?:\w+:)?' + local_name + rb'\b[^>]*>'
    root_start = re.search(root_pattern, original).group()
    declarations = re.findall(rb'xmlns:([\w]+)="([^"]+)"', root_start)
    for prefix, uri in declarations:
        ET.register_namespace(prefix.decode(), uri.decode())
    result = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    opening = re.search(root_pattern, result).group()
    extras = b"".join(b' xmlns:' + prefix + b'="' + uri + b'"' for prefix, uri in declarations if b"xmlns:" + prefix + b"=" not in opening)
    return result.replace(opening, opening[:-1] + extras + b">", 1)


def build_geo_template(source: str | Path, destination: str | Path) -> Path:
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ContractInputError("Исходник и шаблон должны быть разными файлами.")
    with ZipFile(source) as archive:
        original = archive.read("word/document.xml")
        root = ET.fromstring(original)
        paragraphs = root.findall(".//w:p", NS)
        texts = [paragraph_text(paragraph) for paragraph in paragraphs]
        if not any("УСЛУГ ПО ГЕОМАРКЕТИНГУ" in text.upper() for text in texts):
            raise ContractInputError("Это не ожидаемый образец GEO.")
        preamble = next((text for text in texts if "именуемое в дальнейшем «Исполнитель»" in text), "")
        party_pattern = r"(.+?) \(ОГРН (\d+), ИНН (\d+), КПП (\d+)\), в лице (.+?), именуемое в дальнейшем «(Исполнитель|Заказчик)»"
        parties = list(re.finditer(party_pattern, preamble))
        if len(parties) != 2:
            raise ContractInputError("Не удалось однозначно выделить обе стороны образца GEO.")
        # The second match includes the connective after the first party.
        source_names = []
        for match in parties:
            name, ogrn, inn, kpp, representative, role = match.groups()
            if role == "Заказчик":
                name = name.split("с одной стороны, и ")[-1]
            prefix = "executor" if role == "Исполнитель" else "client"
            source_names.append(name)
            new = (f"{{{{ {prefix}.name }}}} (ОГРН {{{{ {prefix}.ogrn }}}}, ИНН {{{{ {prefix}.inn }}}}, "
                   f"КПП {{{{ {prefix}.kpp }}}}), в лице {{{{ geo.{'executor' if prefix == 'executor' else 'customer'}_representative }}}}")
            old = f"{name} (ОГРН {ogrn}, ИНН {inn}, КПП {kpp}), в лице {representative}"
            for paragraph in paragraphs:
                if old in paragraph_text(paragraph):
                    replace_text(paragraph, old, new)
        number_match = re.search(r"ДОГОВОР №\s*([^\s]+)", texts[0])
        # The title has line breaks stored as w:br, absent from paragraph_text.
        if not number_match:
            raise ContractInputError("В образце не найден номер.")
        number = re.match(r"[\dA-Za-zА-Яа-яЁё./-]+?\d(?=ВОЗМЕЗДНОГО|$)", number_match[1])
        number = number[0] if number else re.search(r"\d{2}-\d{2}/\d{2}", number_match[1])[0]
        date = next((re.search(r"«\d{2}»\s+\S+\s+\d{4}\s*г\.", text) for text in texts if re.search(r"«\d{2}»\s+\S+\s+\d{4}\s*г\.", text)), None)
        city = next((re.search(r"^г\.\s*(.+?)\s{2,}", text) for text in texts if re.search(r"^г\.\s*(.+?)\s{2,}", text)), None)
        if date is None or city is None:
            raise ContractInputError("В образце не распознаны город и дата.")
        price = next((re.search(r"\d[\d \u00a0]*\([а-яё -]+\) рублей \d{2} копеек", text, flags=re.I) for text in texts if text.startswith("5.1.")), None)
        if price is None:
            raise ContractInputError("Не распознана стоимость в п. 5.1.")
        amount_occurrences = sum(text.count(price[0]) for text in texts)
        if amount_occurrences != 2:
            raise ContractInputError("Ожидалось два вхождения суммы (п. 5.1 и приложение №1).")
        footer_index = 0
        for paragraph in paragraphs:
            replace_text(paragraph, number, "{{ contract.number }}")
            replace_text(paragraph, date[0], "{{ contract.date_long }}")
            replace_text(paragraph, price[0], "{{ contract.amount_full }}")
            text = paragraph_text(paragraph)
            if "ОГРН:" in text and "БИК:" in text:
                if footer_index >= 2:
                    raise ContractInputError("Неоднозначная таблица реквизитов.")
                prefix = ("executor", "client")[footer_index]
                footer_index += 1
                # Final table is ordered: executor column, customer column.
                mapping = (
                    (r"ОГРН:\s*(\d+)", "ogrn"), (r"ИНН/КПП:\s*(\d+)", "inn"),
                    (r"ИНН/КПП:.*? / (\d+)", "kpp"), (r"Адрес:\s*(.*?)Тел\.", "address"),
                    (r"Тел\.:\s*(.*?)E-mail:", "phone"), (r"E-mail:\s*(.*?)Банк:", "email"),
                    (r"Банк:\s*(.*?)Р/с:", "bank_name"), (r"Р/с:\s*(\d+)", "account"),
                    (r"К/с:\s*(\d+)", "correspondent_account"), (r"БИК:\s*(\d+)", "bik"),
                    (r"БИК:\s*\d+(.*?)_{3,}", "signer_position"), (r"/\s*([^/]+?)\s*/М\.П\.", "signer_name"),
                )
                replacements = []
                for pattern, field in mapping:
                    match = re.search(pattern, text)
                    if match is None:
                        raise ContractInputError("Не распознано поле реквизитов: " + field)
                    replacements.append((match[1], f"{{{{ {prefix}.{field} }}}}"))
                # Replace by span, not by global value (shared bank details repeat).
                for old, new in replacements:
                    replace_text(paragraph, old, new)
        if footer_index != 2:
            raise ContractInputError("Ожидались реквизиты обеих сторон.")
        # Names in final table and clause 2.3 must not retain the example's client.
        tables = root.findall(".//w:tbl", NS)
        final_table = tables[-1]
        name_paragraphs = [p for p in final_table.findall(".//w:p", NS) if paragraph_text(p).startswith(("ООО ", "Общество "))]
        if len(name_paragraphs) != 2:
            raise ContractInputError("Не распознаны названия сторон в таблице реквизитов.")
        for prefix, paragraph in zip(("executor", "client"), name_paragraphs):
            old_name = paragraph_text(paragraph)
            for p in paragraphs:
                replace_text(p, old_name, f"{{{{ {prefix}.name }}}}")
        object_paragraph = next(p for p in paragraphs if paragraph_text(p).startswith("1. Площадка и объект продвижения:"))
        object_name = re.search(r"карточка Заказчика «(.+?)»", paragraph_text(object_paragraph))
        if object_name is None:
            raise ContractInputError("Не найден объект продвижения.")
        replace_text(object_paragraph, object_name[1], "{{ brand.name }}")
        queries_index = next(i for i, text in enumerate(texts) if "ПЕРЕЧЕНЬ ЦЕЛЕВЫХ ЗАПРОСОВ (СЕМАНТИКА)" in text)
        query_paragraphs = [p for p in paragraphs[queries_index + 1:] if paragraph_text(p).startswith("1. ")]
        if len(query_paragraphs) != 1:
            raise ContractInputError("Не выделен перечень целевых запросов.")
        _replace_entire_paragraph(query_paragraphs[0], "{{ geo.target_queries }}")
        for paragraph in paragraphs:
            replace_text(paragraph, city[1], "{{ geo.city }}")
        # The supplied sample limited the work schedule to renewals, leaving the
        # initial paid period undefined. Apply the reviewed correction on import.
        for paragraph in paragraphs:
            if paragraph_text(paragraph).startswith("2. Срок оказания услуг: каждый последующий отчетный период"):
                _replace_entire_paragraph(paragraph,
                    "2. Срок оказания услуг: первый отчетный период (30 календарных дней), "
                    "а также каждый последующий отчетный период при пролонгации Договора.")
            if paragraph_text(paragraph).startswith("3. Стоимость Пакета «СОПРОВОЖДЕНИЕ» (каждый последующий отчетный период):"):
                replace_text(paragraph, "каждый последующий отчетный период", "каждый отчетный период")
        document = _serialize(root, original)
        final_text = "\n".join(paragraph_text(p) for p in paragraphs)
        source_identifiers = [value for match in parties for value in match.groups()[1:4]]
        if any(value in final_text for value in [*source_names, *source_identifiers, number, date[0], price[0]]):
            raise ContractInputError("В шаблоне остались данные исходного договора.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(destination, "w", compression=ZIP_DEFLATED) as output:
            for name in archive.namelist():
                if name == "word/document.xml":
                    data = document
                elif name == "docProps/core.xml":
                    data = b'<?xml version="1.0" encoding="UTF-8"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"/>'
                else:
                    data = archive.read(name)
                output.writestr(name, data)
    return destination


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("destination")
    args = parser.parse_args()
    build_geo_template(args.source, args.destination)
