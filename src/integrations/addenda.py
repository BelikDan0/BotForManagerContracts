"""Explicit amendments, clause replacements and portable DOCX rendering."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.invoices import InvoiceInputError
from src.integrations.bank_simulation import money


class AddendumError(InvoiceInputError):
    pass


HELP = ('Отправьте анкету одним сообщением. Обязательны дата документа, дата вступления '
        'допсоглашения в силу и хотя бы один изменяемый пункт договора. '
        '«Вступает» — когда начинают действовать изменения. «Окончание» — новый срок '
        'окончания самого договора. Это разные даты. '
        'Добавляйте только те поля, которые действительно меняете; для изменения срока '
        'строки суммы, услуг и оплаты не нужны.')
CUSTOMER_FIELDS = {'адрес':'address','подписант':'signer_name','должность':'signer_position','основание':'signer_basis'}
BANK_FIELDS = {'банк':'bank_name','счёт':'account','корсчёт':'correspondent_account','бик':'bik'}


def stage_basis(stage):
    if stage.get('due_date'):
        return date.fromisoformat(stage['due_date']).strftime('%d.%m.%Y')
    from src.integrations.financial_plan import EVENT_LABELS, DAY_LABELS
    event = EVENT_LABELS.get(stage.get('due_event'), 'событие по договору')
    offset = stage.get('due_offset_days')
    suffix = f" + {offset} {DAY_LABELS.get(stage.get('due_day_type'), 'дней')}" if offset is not None else ''
    return f'ожидает события: {event}{suffix}'


def addendum_guide(before, today):
    """Use this contract's IDs; placeholders never propose an unintended price change."""
    lines = [HELP,
        'Заготовка — замените ДД.ММ.ГГГГ, НОМЕР и текст своими значениями:\n'
        f'дата = {today:%d.%m.%Y}\nвступает = ДД.ММ.ГГГГ\n'
        'пункт НОМЕР = полный новый текст пункта из вашего договора',
        'Если продлеваете договор, добавьте:\nокончание = ДД.ММ.ГГГГ',
        'Сохранённые услуги и этапы (ниже указаны текущие суммы):']
    for key, row in before['services'].items():
        lines.append(f'Услуга ID {key}: {row["name"]} · {row["amount"]} ₽')
    for key, row in before['stages'].items():
        lines.append(f'Этап ID {key}: {row["stage_name"]} · {stage_basis(row)} · {row["amount_due"]} ₽')
    if before['services'] and before['stages']:
        price = ['Только если меняете стоимость: добавьте нужные строки с вашими ID, '
                 'заменив НОВАЯ_СУММА и дату. Не копируйте все строки для изменения одного срока.',
                 'сумма = НОВАЯ_ОБЩАЯ_СУММА']
        price += [f'услуга {key} = НОВАЯ_СУММА_УСЛУГИ' for key in before['services']]
        price += [f'этап {key} = ДД.ММ.ГГГГ | НОВАЯ_СУММА_ЭТАПА' for key in before['stages']]
        lines.append('\n'.join(price))
    if any(not row.get('due_date') and row.get('due_event') for row in before['stages'].values()):
        lines.append('Для этапа «ожидает события» строка «этап ID = дата | сумма» '
                     'заменит привязку к событию конкретной датой оплаты. Указывайте её '
                     'только если хотите изменить и срок оплаты. Перед сохранением бот покажет это изменение.')
    lines.append('Другие изменения: предмет, исполнитель (ID юрлица), адрес, подписант, должность, '
                 'основание, банк, счёт, корсчёт, бик. '
                 'Добавление начисления: новый этап = название | дата оплаты | сумма | начало периода | конец периода.')
    return lines


def validate_stage_date(stage, effective_date):
    """A deliberate calendar date may replace an unresolved event; paid stages stay protected by the service."""
    due = stage.get('due_date')
    if due and due < effective_date:
        raise AddendumError('Прежний срок оплаты этапа раньше даты вступления допсоглашения. Такой прошлый этап менять нельзя.')
    if due is None and not stage.get('due_event'):
        raise AddendumError('У этапа не сохранены ни дата, ни событие оплаты. Сначала сверьте график договора.')


def parse_day(value):
    try:
        from datetime import datetime
        return datetime.strptime(value.strip(), '%d.%m.%Y').date().isoformat()
    except (ValueError, AttributeError):
        raise AddendumError('Дата должна иметь формат ДД.ММ.ГГГГ.') from None


def parse_addendum(text):
    if not isinstance(text, str) or len(text) > 18000:
        raise AddendumError('Анкета должна быть текстом до 18000 символов.')
    result = {'contract':{}, 'customer':{}, 'bank':{}, 'services':{}, 'stages':{}, 'new_stages':[], 'clauses':{}}
    seen = set()
    try:
        for line in text.splitlines():
            if not line.strip():
                continue
            key, value = [x.strip() for x in line.split('=', 1)]
            key = key.lower()
            if not key or not value or len(value) > 4000 or key in seen and key != 'новый этап':
                raise AddendumError('Пустое или повторное поле анкеты.')
            seen.add(key)
            if key in ('дата', 'вступает'):
                result['document_date' if key == 'дата' else 'effective_date'] = parse_day(value)
            elif re.fullmatch(r'пункт \d{1,2}(?:\.\d{1,2}){1,2}\.?', key):
                ref = key[6:].rstrip('.')
                if any(ref == r or ref.startswith(r+'.') or r.startswith(ref+'.') for r in result['clauses']):
                    raise AddendumError('Нельзя одновременно заменять пункт и его подпункт.')
                result['clauses'][ref] = value
            elif key == 'сумма':
                result['contract']['total_amount'] = str(money(value))
            elif key == 'предмет':
                result['contract']['subject'] = value
            elif key == 'окончание':
                result['contract']['end_date'] = parse_day(value)
            elif key == 'исполнитель':
                if not re.fullmatch(r'[1-9]\d{0,9}', value):
                    raise AddendumError('Исполнитель задаётся внутренним ID юрлица агентства.')
                result['contract']['executor_legal_entity_id'] = int(value)
            elif key in CUSTOMER_FIELDS:
                if key != 'адрес' and len(value) > 255:
                    raise AddendumError('ФИО, должность и основание: не более 255 символов.')
                result['customer'][CUSTOMER_FIELDS[key]] = value
            elif key in BANK_FIELDS:
                field = BANK_FIELDS[key]
                if field != 'bank_name' and not re.fullmatch(r'\d{'+str(9 if field == 'bik' else 20)+'}', value, re.ASCII):
                    raise AddendumError('Проверьте длину и цифры банковских реквизитов.')
                result['bank'][field] = value
            elif re.fullmatch(r'услуга [1-9]\d{0,9}', key):
                result['services'][key[7:]] = str(money(value))
            elif re.fullmatch(r'этап [1-9]\d{0,9}', key):
                day, amount = [x.strip() for x in value.split('|')]
                result['stages'][key[5:]] = {'due_date':parse_day(day), 'amount_due':str(money(amount))}
            elif key == 'новый этап':
                name, day, amount, start, end = [x.strip() for x in value.split('|')]
                if not name or len(name) > 255:
                    raise AddendumError('Название этапа должно содержать от 1 до 255 символов.')
                result['new_stages'].append({'stage_name':name, 'due_date':parse_day(day),
                    'amount_due':str(money(amount)), 'period_start':parse_day(start), 'period_end':parse_day(end)})
            else:
                raise AddendumError('Неизвестное поле. Используйте названия из подсказки.')
    except AddendumError:
        raise
    except (ValueError, TypeError):
        raise AddendumError('Проверьте формат строк: поле = значение; этапы разделяются знаком |.') from None
    missing = [label for key, label in (
        ('document_date', 'дата документа («дата = ДД.ММ.ГГГГ»)'),
        ('effective_date', 'дата вступления («вступает = ДД.ММ.ГГГГ»)'),
        ('clauses', 'новая редакция пункта («пункт НОМЕР = новый текст»)')) if not result.get(key)]
    if missing:
        raise AddendumError('Не хватает: '+ '; '.join(missing)+
                            '. Отправьте всю анкету одним сообщением. «Вступает» задаёт дату начала изменений, а не сами изменения.')
    if result['effective_date'] < result['document_date']:
        raise AddendumError('Дата вступления не может быть раньше даты документа.')
    if len(result['clauses']) > 20 or len(result['new_stages']) > 24:
        raise AddendumError('За одно допсоглашение: до 20 пунктов и 24 новых этапов.')
    if 'end_date' in result['contract'] and result['contract']['end_date'] < result['effective_date']:
        raise AddendumError('Окончание договора не может быть раньше вступления допсоглашения.')
    for row in list(result['stages'].values()) + result['new_stages']:
        if row['due_date'] < result['effective_date']:
            raise AddendumError('Изменяемые и новые сроки оплаты должны быть не раньше даты вступления.')
        if row.get('period_end') and (row['period_end'] < row['period_start'] or row['period_start'] < result['effective_date']):
            raise AddendumError('Новый период должен начинаться не раньше вступления и заканчиваться после начала.')
    financial = 'total_amount' in result['contract'] or result['services']
    if financial and not (result['stages'] or result['new_stages']):
        raise AddendumError('При изменении цены явно укажите изменения графика оплаты.')
    if 'total_amount' in result['contract'] and not result['services']:
        raise AddendumError('При изменении цены договора явно укажите суммы услуг.')
    return result


def signature(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]


def apply_changes(before, changes):
    after = deepcopy(before)
    after['contract'].update(changes['contract'])
    after['customer'].update(changes['customer'])
    after['customer']['bank_details'] = {**(after['customer'].get('bank_details') or {}), **changes['bank']}
    for key, value in changes['services'].items():
        if key not in after['services']:
            ids = ', '.join(before['services']) or 'нет'
            raise AddendumError(f'Услуги ID {key} нет в выбранном договоре. Доступные ID услуг: {ids}. '
                                f'Замените строку «услуга {key} = …» на строку с ID из списка выбранного договора.')
        after['services'][key]['amount'] = value
    for key, value in changes['stages'].items():
        if key not in after['stages']:
            ids = ', '.join(before['stages']) or 'нет'
            raise AddendumError(f'Этапа ID {key} нет в выбранном договоре. Доступные ID этапов: {ids}. '
                                f'Замените строку «этап {key} = …» на строку с ID из списка выбранного договора.')
        after['stages'][key].update(value)
        after['stages'][key].update(due_event=None, due_offset_days=None, due_day_type=None)
    if changes['services'] and sum(Decimal(s['amount']) for s in after['services'].values()) != Decimal(after['contract']['total_amount']):
        raise AddendumError('Сумма услуг должна совпадать с новой стоимостью договора.')
    return after


def addendum_lines(snapshot):
    c = snapshot['changes']
    lines = [f'ДОПОЛНИТЕЛЬНОЕ СОГЛАШЕНИЕ № {snapshot.get("number", "будет присвоен")}',
        f'к договору № {snapshot["contract_number"]} от {snapshot["agreement_date"]}',
        f'Дата: {c["document_date"]}. Вступает в силу: {c["effective_date"]}.',
        f'Заказчик: {snapshot["before"]["customer"]["legal_entity_name"]}, ИНН {snapshot["before"]["customer"]["inn"]}.',
        f'Исполнитель: {snapshot["executor"]["name"]}, ИНН {snapshot["executor"]["inn"]}.',
        'Стороны согласовали следующие изменения договора:']
    lines += [f'Пункт {ref} изложить в следующей редакции: «{text}».' for ref, text in c['clauses'].items()]
    for key, value in c['contract'].items():
        label = {'total_amount':'Стоимость договора','subject':'Предмет','end_date':'Окончание договора','executor_legal_entity_id':'Новое юрлицо исполнителя (ID)'}[key]
        if key == 'executor_legal_entity_id':
            value = f'{snapshot["new_executor"]["name"]}, ИНН {snapshot["new_executor"]["inn"]}'
        lines.append(f'{label}: {value}.')
    for key, value in c['customer'].items():
        lines.append(f'Реквизиты заказчика · {next(k for k,v in CUSTOMER_FIELDS.items() if v==key)}: {value}.')
    for key, value in c['bank'].items():
        lines.append(f'Банковские реквизиты заказчика · {next(k for k,v in BANK_FIELDS.items() if v==key)}: {value}.')
    for key, value in c['services'].items():
        lines.append(f'Услуга «{snapshot["before"]["services"][key]["name"]}»: {value} {snapshot["currency"]}.')
    for key, value in c['stages'].items():
        lines.append(f'Этап «{snapshot["before"]["stages"][key]["stage_name"]}»: срок {value["due_date"]}, сумма {value["amount_due"]} {snapshot["currency"]}.')
    for row in c['new_stages']:
        lines.append(f'Новый этап «{row["stage_name"]}»: {row["due_date"]}, {row["amount_due"]} {snapshot["currency"]}, период {row["period_start"]} — {row["period_end"]}.')
    lines += ['Остальные условия договора сохраняют силу.', 'Изменения применяются с указанной даты после подписания сторонами.',
              'Заказчик: __________________    Исполнитель: __________________']
    return lines


def render_addendum_docx(snapshot, path):
    w = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    ET.register_namespace('w', w)
    root = ET.Element(f'{{{w}}}document'); body = ET.SubElement(root, f'{{{w}}}body')
    for line in addendum_lines(snapshot):
        p = ET.SubElement(body, f'{{{w}}}p'); r = ET.SubElement(p, f'{{{w}}}r')
        ET.SubElement(r, f'{{{w}}}t').text = line
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w', ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr('_rels/.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr('word/document.xml', ET.tostring(root, encoding='utf-8', xml_declaration=True))
    return path


def generate_addendum_files(snapshot, directory, *, libreoffice_path=None):
    from src.integrations.contract_documents import convert_docx_to_pdf
    word = render_addendum_docx(snapshot, Path(directory)/'addendum.docx')
    return word, convert_docx_to_pdf(word, libreoffice_path)


def numbered_clauses(text, *, strict=True):
    """Headings delimit clauses; repeated appendix references cannot prove a source."""
    matches = list(re.finditer(r'(?m)^[ \t]*(\d{1,2}(?:\.\d{1,2}){0,4})\.?[ \t]+', text))
    clauses, ambiguous = {}, set()
    for index, match in enumerate(matches):
        ref = match[1]
        if '.' not in ref:
            continue  # Root headings and numbered lists often repeat in annexes.
        if ref in clauses:
            ambiguous.add(ref)
        end = matches[index+1].start() if index+1<len(matches) else len(text)
        clauses[ref] = text[match.start():end].strip()
    if ambiguous and strict:
        raise AddendumError('Нумерация исходного договора неоднозначна. Нужна ручная сверка пунктов.')
    return {ref:body for ref,body in clauses.items() if not any(
        ref == repeated or ref.startswith(repeated+'.') or repeated.startswith(ref+'.') for repeated in ambiguous)}


def effective_clause_sources(text, amendments):
    """Keep unchanged clauses and replace entire clauses/subclauses in signing order."""
    clauses = {ref:(body,None) for ref,body in numbered_clauses(text, strict=False).items()}
    for amendment in amendments:
        replacements = amendment['changes']['clauses']
        for ref,body in replacements.items():
            if ref not in clauses:
                raise AddendumError('Изменяемый пункт не найден однозначно в исходном тексте.')
            for old in list(clauses):
                # Parent headings can contain old prose about a replaced subclause.
                if old == ref or old.startswith(ref+'.') or ref.startswith(old+'.'):
                    del clauses[old]
            clauses[ref] = (f'{ref} {body}',amendment)
    return clauses
