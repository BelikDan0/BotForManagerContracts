"""Reproducible, deterministic import of the supplied CRM example."""
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, paragraph_text, replace_text, _replace_entire_paragraph, _serialize


def build_crm_template(source: str | Path, destination: str | Path) -> Path:
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ContractInputError("Исходник и шаблон должны быть разными файлами.")
    with ZipFile(source) as archive:
        original = archive.read("word/document.xml")
        root = ET.fromstring(original)
        paragraphs = root.findall(".//w:p", NS)
        texts = [paragraph_text(p) for p in paragraphs]
        if not texts or not texts[0].startswith("ДОГОВОР НА ОКАЗАНИЕ УСЛУГ № ") or not any("CRM стратегии" in t for t in texts):
            raise ContractInputError("Это не ожидаемый CRM-образец.")
        number = texts[0].split("№ ", 1)[1].strip()
        preamble = next((p for p in paragraphs if 'именуемое в дальнейшем «Исполнитель»' in paragraph_text(p)), None)
        if preamble is None:
            raise ContractInputError("Не найдена преамбула CRM.")
        _replace_entire_paragraph(preamble,
            "{{ crm.executor_preamble }}, с одной стороны, и {{ crm.client_preamble }}, с другой стороны, "
            "совместно именуемые «Стороны», заключили настоящий договор (далее – «Договор») о нижеследующем:")
        validity = [p for p in paragraphs if paragraph_text(p).startswith("Договор вступает в силу с ")]
        if len(validity) != 1:
            raise ContractInputError("Не распознан срок CRM.")
        match = re.match(r"Договор вступает в силу с (.+?) и действует до (.+? года)\.(.*)", paragraph_text(validity[0]))
        if match is None:
            raise ContractInputError("Не распознаны даты действия CRM.")
        _replace_entire_paragraph(validity[0],
            "Договор вступает в силу с {{ contract.start_date_long }} и действует до {{ contract.end_date_long }}." + match[3])
        # Original section 2.2 refers to dates in the annex but the example omitted
        # them there. Populate its existing blank paragraph without changing stages.
        task_indices = [i for i, text in enumerate(texts) if text == "ЗАДАНИЕ"]
        if len(task_indices) != 1 or texts[task_indices[0] + 1].strip():
            raise ContractInputError("Не распознано место срока в приложении CRM.")
        _replace_entire_paragraph(paragraphs[task_indices[0] + 1],
            "Срок оказания услуг: с {{ contract.start_date_long }} по {{ contract.end_date_long }}.")
        court = [p for p in paragraphs if paragraph_text(p).startswith("Все споры подлежат разрешению в ")]
        if len(court) != 1:
            raise ContractInputError("Не распознан пункт о суде CRM.")
        _replace_entire_paragraph(court[0], "Все споры подлежат разрешению в {{ crm.court }}.")
        # Both main agreement and annex contain the same requisites, ordered
        # customer first, executor second. The role must not follow a bank value.
        blocks = [p for p in paragraphs if "БИК:" in paragraph_text(p) and "Р/с:" in paragraph_text(p)]
        if len(blocks) != 4:
            raise ContractInputError("Ожидались четыре блока реквизитов CRM.")
        for i, paragraph in enumerate(blocks):
            prefix = "client" if i % 2 == 0 else "executor"
            text = paragraph_text(paragraph)
            patterns = [(r"Адрес:\s*(.*?)Тел\.", "address"), (r"Тел\.:\s*(.*?)E-mail:", "phone"),
                        (r"E-mail:\s*(.*?)Банк:", "email"), (r"Банк:\s*(.*?)Р/с:", "bank_name"),
                        (r"Р/с:\s*(\d+)", "account"), (r"К/с:\s*(\d+)", "correspondent_account"),
                        (r"БИК:\s*(\d+)", "bik"), (r"БИК:\s*\d+(.*?)_{3,}", "signer_position"),
                        (r"_{3,}\s*/\s*([^/]+?)\s*/", "signer_name")]
            for pattern, field in patterns:
                m = re.search(pattern, text)
                if m is None:
                    raise ContractInputError("Не распознаны реквизиты CRM: " + field)
                replace_text(paragraph, m[1], "{{ " + prefix + "." + field + " }}")
            for pattern, value in (
                (r"ОГРНИП:\s*\d+", "{{ crm.client_ogrn_label }} {{ client.ogrn }}"),
                (r"ИНН:\s*\d+", "{{ crm.client_inn_details }}"),
                (r"ОГРН:\s*\d+", "{{ crm.executor_ogrn_label }} {{ executor.ogrn }}"),
                (r"ИНН/КПП:\s*\d+\s*/\s*\d+", "{{ crm.executor_inn_details }}"),
            ):
                m = re.search(pattern, paragraph_text(paragraph))
                if m:
                    replace_text(paragraph, m[0], value)
        # Party names sit in separate paragraphs in this form.
        for i, p in enumerate(paragraphs):
            if i + 1 < len(paragraphs) and paragraphs[i + 1] in blocks:
                prefix = "client" if blocks.index(paragraphs[i + 1]) % 2 == 0 else "executor"
                _replace_entire_paragraph(p, "{{ " + prefix + ".name }}")
        amount_full = re.compile(r"\d[\d \u00a0]*\([а-яё -]+\) рублей \d{2} копеек", re.I)
        full_count, total_count = 0, 0
        for p in paragraphs:
            text = paragraph_text(p)
            if text.lstrip().startswith("г.") and "«" in text:
                _replace_entire_paragraph(p, "г. {{ crm.city }}                           {{ contract.date_long }}")
            replace_text(p, number, "{{ contract.number }}")
            for m in amount_full.finditer(text):
                replace_text(p, m[0], "{{ contract.amount_full }}")
                full_count += 1
            if re.fullmatch(r"\s*\d[\d \u00a0]*рублей\s*", text):
                _replace_entire_paragraph(p, "{{ contract.amount_numeric }}")
                total_count += 1
            for m in re.finditer(r"«\d{2}»\s+\S+\s+\d{4}\s*(?:года|г\.)", paragraph_text(p)):
                replace_text(p, m[0], "{{ contract.date_long }}")
        if (full_count, total_count) != (1, 1):
            raise ContractInputError("Ожидались сумма прописью и итог в таблице CRM.")
        final = '\n'.join(paragraph_text(p) for p in paragraphs)
        if re.search(r'\b\d{10,20}\b|[\w.-]+@[\w.-]+', final) or any(value in final for value in (number, "Кузнецова", "Лебедев", "Эталон Маркетинг", "Южноморск")):
            raise ContractInputError("В CRM-шаблоне остались данные исходного примера.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as output:
            for name in archive.namelist():
                data = archive.read(name)
                if name == 'word/document.xml':
                    data = _serialize(root, original)
                elif name == 'docProps/core.xml':
                    data = b'<?xml version="1.0"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"/>'
                output.writestr(name, data)
    return destination


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('source')
    parser.add_argument('destination')
    args = parser.parse_args()
    build_crm_template(args.source, args.destination)
