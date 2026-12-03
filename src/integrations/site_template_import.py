"""Reproducible import of the supplied website development agreement."""
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, paragraph_text, replace_text, _replace_entire_paragraph, _serialize


def build_site_template(source: str | Path, destination: str | Path) -> Path:
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ContractInputError('Исходник и шаблон должны быть разными файлами.')
    with ZipFile(source) as archive:
        original = archive.read('word/document.xml')
        root = ET.fromstring(original)
        ps = root.findall('.//w:p', NS)
        def one(prefix):
            found = [p for p in ps if paragraph_text(p).startswith(prefix)]
            if len(found) != 1:
                raise ContractInputError('Неожиданная структура Site: ' + prefix)
            return found[0]
        if not any(paragraph_text(p) == 'НА РАЗРАБОТКУ САЙТА' for p in ps):
            raise ContractInputError('Это не ожидаемый Site-образец.')
        _replace_entire_paragraph(one('ДОГОВОР №'), 'ДОГОВОР № {{ contract.number }}')
        _replace_entire_paragraph(one('г.'), 'г. {{ site.city }}                           {{ contract.date_long }}')
        preamble = [p for p in ps if 'именуемое в дальнейшем «Исполнитель»' in paragraph_text(p)]
        if len(preamble) != 1:
            raise ContractInputError('Не найдена преамбула Site.')
        _replace_entire_paragraph(preamble[0],
            '{{ site.executor_preamble }}, с одной стороны, и {{ site.client_preamble }}, с другой стороны, '
            'совместно именуемые «Стороны», заключили настоящий договор (далее — «Договор») о нижеследующем:')
        domain = re.search(r'по адресу (https?://\S+) \(далее', paragraph_text(one('Сайт —')))
        brand = re.search(r'Бренд: (.+?)\. Сфера деятельности: (.+)\.', paragraph_text(one('1. Заказчик:')))
        site_name = re.search(r'Заказчику Сайт (.+?) в соответствии', paragraph_text(one('2.1.')))
        if any(m is None for m in (domain, brand, site_name)):
            raise ContractInputError('Не распознаны название, сфера и домен Site.')
        replace_text(one('2.1.'), site_name[1], '{{ brand.name }} ({{ site.activity }})')
        _replace_entire_paragraph(one('1. Заказчик:'), '1. Заказчик: {{ client.name }}. Бренд: {{ brand.name }}. Сфера деятельности: {{ site.activity }}.')
        _replace_entire_paragraph(one('Приложение № 1 к Договору'), 'Приложение № 1 к Договору № {{ contract.number }} от {{ contract.date }}')
        for i in range(1, 5):
            paragraph = one('Этап ' + str(i) + '.')
            match = re.search(r'\d{2}\.\d{2}\.\d{4}', paragraph_text(paragraph))
            if match is None:
                raise ContractInputError('Не распознан срок этапа Site.')
            key = 'site.stage_' + str(i) + '_end' if i < 4 else 'contract.end_date'
            replace_text(paragraph, match[0], '{{ ' + key + ' }}')
        tax_paragraph = one('4.1. Общая стоимость')
        tax = re.search(r'копеек\. (.+)\.$', paragraph_text(tax_paragraph))
        if tax is None:
            raise ContractInputError('Не распознана налоговая формулировка Site.')
        replace_text(tax_paragraph, tax[1], '{{ site.tax_statement }}')
        money = r'\d[\d \u00a0]*\([а-яё -]+\) рублей \d{2} копеек'
        full = list(re.finditer(money, paragraph_text(tax_paragraph), flags=re.I))
        if len(full) != 1:
            raise ContractInputError('Не распознана общая стоимость Site.')
        replace_text(tax_paragraph, full[0][0], '{{ contract.amount_full }}')
        payment = one('4.2. Оплата производится')
        halves = list(re.finditer(money, paragraph_text(payment), flags=re.I))
        if len(halves) != 2 or halves[0][0] != halves[1][0]:
            raise ContractInputError('Ожидались две равные части оплаты Site.')
        # Identical 50% amounts deliberately use the same computed value.
        replace_text(payment, halves[0][0], '{{ site.advance_full }}')
        appendix_price = one('9. Стоимость работ')
        short = list(re.finditer(r'\d[\d \u00a0]*рублей', paragraph_text(appendix_price)))
        if len(short) != 3 or short[1][0] != short[2][0]:
            raise ContractInputError('Не распознаны общая стоимость и две части в ТЗ Site.')
        replace_text(appendix_price, short[0][0], '{{ contract.amount_numeric }}')
        replace_text(appendix_price, short[1][0], '{{ site.advance_numeric }}')
        court = one('12.3.')
        match = re.search(r'спор передается в (.+)\.$', paragraph_text(court))
        if match is None:
            raise ContractInputError('Не распознан суд Site.')
        replace_text(court, match[1], '{{ site.court }}')
        # Each main requisites paragraph has line breaks preserved in its runs;
        # the corresponding annex paragraph repeats name, position and signature.
        blocks = [p for p in ps if 'ОГРН' in paragraph_text(p) and 'БИК:' in paragraph_text(p)]
        if len(blocks) != 2:
            raise ContractInputError('Ожидались реквизиты обеих сторон Site.')
        source_names = []
        for p, prefix in zip(blocks, ('client', 'executor')):
            content = paragraph_text(p)
            name = content.split('ОГРН')[0]
            source_names.append(name)
            mapping = [(r'Адрес:\s*(.*?)Тел\.', 'address'), (r'Тел\.:\s*(.*?)E-mail:', 'phone'),
                       (r'E-mail:\s*(.*?)Банк:', 'email'), (r'Банк:\s*(.*?)Р/с:', 'bank_name'),
                       (r'Р/с:\s*(\d+)', 'account'), (r'К/с:\s*(\d+)', 'correspondent_account'),
                       (r'БИК:\s*(\d+)', 'bik'), (r'БИК:\s*\d+(.*?)_{3,}', 'signer_position'),
                       (r'_{3,}\s*/\s*([^/]+?)\s*/', 'signer_name')]
            replacements = [(name, '{{ ' + prefix + '.name }}')]
            for pattern, field in mapping:
                found = re.search(pattern, content)
                if found is None:
                    raise ContractInputError('Не распознаны реквизиты Site: ' + field)
                replacements.append((found[1], '{{ ' + prefix + '.' + field + ' }}'))
            for target in ps:
                if paragraph_text(target).startswith(name):
                    for old, new in replacements:
                        replace_text(target, old, new)
                    patterns = [(r'ОГРНИП:\s*\d+', '{{ site.client_ogrn_label }} {{ client.ogrn }}'),
                                (r'ИНН:\s*\d+', '{{ site.client_inn_details }}'),
                                (r'ОГРН:\s*\d+', '{{ site.executor_ogrn_label }} {{ executor.ogrn }}'),
                                (r'ИНН/КПП:\s*\d+\s*/\s*\d+', '{{ site.executor_inn_details }}')]
                    for pattern, new in patterns:
                        found = re.search(pattern, paragraph_text(target))
                        if found:
                            replace_text(target, found[0], new)
        contact = one('5. Функциональные требования:')
        email = re.search(r'[\w.+-]+@[\w.-]+\.[a-zA-Z]+', paragraph_text(contact))
        if email is None:
            raise ContractInputError('Не найден email заявок Site.')
        replace_text(contact, email[0], '{{ site.application_email }}')
        for p in ps:
            replace_text(p, domain[1], '{{ site.site }}')
        final = '\n'.join(paragraph_text(p) for p in ps)
        if re.search(r'\b\d{10,20}\b|[\w.+-]+@[\w.-]+', final) or any(v in final for v in (*source_names, domain[1], brand[1], 'Южноморск', 'Лебедев', 'Кузнецова', 'Эталон Маркетинг', '26-11/01')):
            raise ContractInputError('В Site-шаблоне остались данные исходного примера.')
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
    build_site_template(args.source, args.destination)
