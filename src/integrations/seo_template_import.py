"""Deterministic import of the supplied two-site SEO form (IP / legal entity)."""
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET

from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, paragraph_text, replace_text, _replace_entire_paragraph, _serialize


def build_seo_template(source: str | Path, destination: str | Path) -> Path:
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ContractInputError("Исходник и шаблон должны быть разными файлами.")
    with ZipFile(source) as archive:
        original = archive.read("word/document.xml")
        root = ET.fromstring(original)
        paragraphs = root.findall(".//w:p", NS)
        texts = [paragraph_text(p) for p in paragraphs]
        def one(pattern):
            matches = [re.search(pattern, t) for t in texts if re.search(pattern, t)]
            if len(matches) != 1:
                raise ContractInputError("Неожиданная структура SEO: " + pattern)
            return matches[0]
        if "ПО SEO-ПРОДВИЖЕНИЮ САЙТА" not in texts:
            raise ContractInputError("Это не ожидаемый SEO-образец.")
        number = one(r"^ДОГОВОР № (.+)$")[1]
        date = one(r"^(«\d{2}» .+? \d{4} г\.)$")[1]
        city = one(r"^г\. (.+)$")[1]
        preamble = one(r'^(.+?) \(ОГРН (\d+), ИНН (\d+), КПП (\d+)\), в лице (.+?), именуемое в дальнейшем «Исполнитель», с одной стороны, и (.+?), ИНН (\d+), ОГРНИП (\d+), (именуемая|именуемый) в дальнейшем «Заказчик»')
        executor, ogrn, inn, kpp, representative, customer, customer_inn, customer_ogrn, reference = preamble.groups()
        sites = one(r"^2\.3\..*?Заказчика: (https?://\S+) и (https?://\S+), при условии")
        region = one(r"^2\.3\..*Регион продвижения – (.+)\.$")[1]
        price = one(r"^5\.1\..*?составляет (.+? копеек)\.")[1]
        replacements = {number: "{{ contract.number }}", date: "{{ contract.date_long }}", price: "{{ contract.amount_full }}",
                        executor: "{{ executor.name }}", customer: "{{ client.name }}",
                        representative: "{{ seo.executor_representative }}", reference: "{{ seo.customer_reference }}",
                        sites[1]: "{{ seo.site_1 }}", sites[2]: "{{ seo.site_2 }}"}
        # Signature blocks repeat short names, positions and abbreviated party names.
        for customer_side, title in ((True, "Заказчик:"), (False, "Исполнитель:")):
            i = texts.index(title)
            paragraph = paragraphs[i + 1]
            text = paragraph_text(paragraph)
            prefix = "client" if customer_side else "executor"
            marker = "ОГРНИП:" if customer_side else "ОГРН:"
            replacements[text.split(marker)[0]] = "{{ " + prefix + ".name }}"
            patterns = [(r"Адрес:\s*(.*?)Тел\.", "address"), (r"Тел\.:\s*(.*?)E-mail:", "phone"),
                        (r"E-mail:\s*(.*?)Банк:", "email"), (r"Банк:\s*(.*?)Р/с:", "bank_name"),
                        (r"Р/с:\s*(\d+)", "account"), (r"К/с:\s*(\d+)", "correspondent_account"),
                        (r"БИК:\s*(\d+)", "bik"), (r"БИК:\s*\d+(.*?)_{3,}", "signer_position"),
                        (r"_{3,}\s*/\s*([^/]+?)\s*/", "signer_name")]
            local = []
            for pattern, field in patterns:
                m = re.search(pattern, text)
                if m is None:
                    raise ContractInputError("Не распознаны реквизиты SEO: " + field)
                local.append((m[1], "{{ " + prefix + "." + field + " }}"))
            # Apply only to this party's blocks; common bank values must not cross parties.
            signature_name = local[-1][0]
            for p in paragraphs:
                t = paragraph_text(p)
                if signature_name in t and "____________" in t:
                    for old, new in local:
                        replace_text(p, old, new)
        replacements.update({ogrn: "{{ executor.ogrn }}", inn: "{{ executor.inn }}", kpp: "{{ executor.kpp }}",
                             customer_inn: "{{ client.inn }}", customer_ogrn: "{{ client.ogrn }}"})
        queries_heading = texts.index("8. Перечень Целевых запросов (базовая выборка)")
        queries_end = next(i for i in range(queries_heading + 1, len(texts)) if texts[i].startswith("Окончательный и расширенный перечень"))
        _replace_entire_paragraph(paragraphs[queries_heading + 1],
            "Семантическое ядро для {{ brand.name }} в регионе {{ seo.region }} (базовая выборка, подлежит расширению/корректировке Сторонами в порядке п. 13.2 Договора):")
        query_paragraphs = paragraphs[queries_heading + 2:queries_end]
        if not query_paragraphs or not all(paragraph_text(p).startswith("• ") for p in query_paragraphs):
            raise ContractInputError("Не распознан перечень запросов SEO.")
        _replace_entire_paragraph(query_paragraphs[0], "{{ seo.target_queries }}")
        parents = {child: parent for parent in root.iter() for child in parent}
        for p in query_paragraphs[1:]:
            parents[p].remove(p)
        for p in root.findall(".//w:p", NS):
            if paragraph_text(p) == "г. " + city:
                _replace_entire_paragraph(p, "г. {{ seo.city }}")
            for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
                replace_text(p, old, new)
            replace_text(p, region, "{{ seo.region }}")
            replace_text(p, city, "{{ seo.city }}")
        from src.integrations.seo_parties import adapt_seo_party_fields
        adapt_seo_party_fields(root)
        final = '\n'.join(paragraph_text(p) for p in root.findall('.//w:p', NS))
        if re.search(r'\b\d{10,20}\b|https?://[^\s]*hleb|[\w.-]+@[\w.-]+', final):
            raise ContractInputError("В SEO-шаблоне остались исходные реквизиты.")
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
    build_seo_template(args.source, args.destination)
