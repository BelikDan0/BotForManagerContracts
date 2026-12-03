"""Deterministically parameterize the supplied two-stage Direct + AI example."""
from copy import deepcopy
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, paragraph_text, replace_text, _replace_entire_paragraph, _serialize


def build_direct_template(source: str | Path, destination: str | Path) -> Path:
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ContractInputError('Исходник и шаблон должны быть разными файлами.')
    with ZipFile(source) as archive:
        original = archive.read('word/document.xml')
        root = ET.fromstring(original)
        paragraphs = root.findall('.//w:p', NS)
        texts = [paragraph_text(p) for p in paragraphs]
        if not any('ВЕДЕНИЮ РЕКЛАМНОГО КАБИНЕТА ЯНДЕКС ДИРЕКТ' in t for t in texts):
            raise ContractInputError('Это не ожидаемый Direct-образец.')
        def one(prefix):
            found = [p for p in paragraphs if paragraph_text(p).startswith(prefix)]
            if len(found) != 1:
                raise ContractInputError('Неожиданная структура Direct: ' + prefix)
            return found[0]
        _replace_entire_paragraph(one('ДОГОВОР №'), 'ДОГОВОР № {{ contract.number }}')
        _replace_entire_paragraph(one('г.'), 'г. {{ direct.city }}                           {{ contract.date_long }}')
        preamble = [p for p in paragraphs if 'именуемое в дальнейшем «Исполнитель»' in paragraph_text(p)]
        if len(preamble) != 1:
            raise ContractInputError('Не найдена преамбула Direct.')
        _replace_entire_paragraph(preamble[0],
            '{{ direct.executor_preamble }}, с одной стороны, и {{ direct.client_preamble }}, с другой стороны, '
            'совместно именуемые «Стороны», заключили настоящий договор (далее — «Договор») о нижеследующем:')
        site = re.search(r'Сайт — сайт Заказчика (\S+),', paragraph_text(one('Сайт — сайт Заказчика')))
        region = re.search(r'географии показов: (.+?)[.;]?$', paragraph_text(one('— настройка аудиторий')))
        address = re.search(r'по адресу: (.+?)\. Исполнитель', paragraph_text(one('2.4.')))
        annex_object = one('1. Объект оказания услуг:')
        annex_address = re.search(r'\(клиника по адресу: (.+?)\)', paragraph_text(annex_object))
        if any(m is None for m in (site, region, address, annex_address)):
            raise ContractInputError('Не распознаны объект, сайт и география Direct.')
        _replace_entire_paragraph(one('ПРИЛОЖЕНИЕ №1 к Договору'),
                                 'ПРИЛОЖЕНИЕ №1 к Договору № {{ contract.number }} от {{ contract.date_long }}')
        # This source has an incorrect fixed annex reference (№3). Always bind it
        # to the same number/date as the main agreement.
        prices = [
            (one('— Этап 1 (Яндекс Директ):'), ('direct.setup_amount_full', 'direct.recurring_amount_full')),
            (one('— Этап 2 (ИИ-модуль, отдельная услуга):'), ('direct.ai_amount_full',)),
            (one('Общая стоимость Услуг за первый отчетный период'), ('contract.amount_full',)),
            (one('3. Стоимость Услуг:'), ('direct.setup_amount_full', 'direct.recurring_amount_full', 'direct.ai_amount_full', 'contract.amount_full')),
        ]
        amount_pattern = r'\d[\d \u00a0]*\([а-яё -]+\) рублей \d{2} копеек'
        for paragraph, keys in prices:
            matches = list(re.finditer(amount_pattern, paragraph_text(paragraph), flags=re.I))
            if len(matches) != len(keys):
                raise ContractInputError('Не распознаны раздельные цены Direct.')
            for match, key in zip(matches, keys):
                replace_text(paragraph, match[0], '{{ ' + key + ' }}')
        tables = root.findall('.//w:tbl', NS)
        requisites = [t for t in tables if any('Р/с:' in paragraph_text(p) for p in t.findall('.//w:p', NS))]
        if len(requisites) != 2:
            raise ContractInputError('Ожидались реквизиты в договоре и приложении Direct.')
        for table in requisites:
            cells = table.findall('w:tr/w:tc', NS)
            if len(cells) != 2:
                raise ContractInputError('Не распознаны колонки сторон Direct.')
            for cell, prefix, role in zip(cells, ('client', 'executor'), ('Заказчик', 'Исполнитель')):
                replacements = [role, '{{ ' + prefix + '.name }}',
                    '{{ direct.' + prefix + '_ogrn_label }} {{ ' + prefix + '.ogrn }}',
                    '{{ direct.' + prefix + '_inn_details }}', 'Адрес: {{ ' + prefix + '.address }}',
                    'Банк: {{ ' + prefix + '.bank_name }}', 'Р/с: {{ ' + prefix + '.account }}',
                    'К/с: {{ ' + prefix + '.correspondent_account }}', 'БИК: {{ ' + prefix + '.bik }}',
                    '{{ ' + prefix + '.signer_position }}', '______________ / {{ ' + prefix + '.signer_name }} /']
                ps = cell.findall('w:p', NS)
                if not ps:
                    raise ContractInputError('Пустая колонка реквизитов Direct.')
                while len(ps) < len(replacements):
                    copy = deepcopy(ps[-1])
                    cell.append(copy)
                    ps.append(copy)
                for p, value in zip(ps, replacements):
                    _replace_entire_paragraph(p, value)
                for p in ps[len(replacements):]:
                    cell.remove(p)
        for p in root.findall('.//w:p', NS):
            for old, new in ((site[1], '{{ direct.site }}'), (region[1], '{{ direct.region }}'),
                             (address[1], '{{ direct.object_address }}'), (annex_address[1], '{{ direct.object_address }}')):
                replace_text(p, old, new)
        final = '\n'.join(paragraph_text(p) for p in root.findall('.//w:p', NS))
        if re.search(r'\b\d{10,20}\b|[\w.-]+@[\w.-]+', final) or any(v in final for v in ('Южноморск', 'Лебедев', 'Кравцова', 'ЯСНАЯ УЛЫБКА', 'Эталон Маркетинг', '26-11/04', site[1])):
            raise ContractInputError('В Direct-шаблоне остались данные исходного примера.')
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
    build_direct_template(args.source, args.destination)
