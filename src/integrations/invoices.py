"""Invoice data and a plain DOCX form. No database, Telegram or inferred tax rules."""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

ZERO = Decimal('0.00')
W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
ET.register_namespace('w', W)


class InvoiceInputError(ValueError):
    pass


def tax_code(value: str) -> str:
    value = value.strip().replace(',', '.').replace('%', '').strip()
    try:
        rate = Decimal(value)
        if not rate.is_finite() or not ZERO <= rate <= 100 or rate != rate.quantize(Decimal('.01')):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise InvoiceInputError('Введите ставку НДС от 0 до 100, не более двух знаков после запятой.') from None
    return 'inc' + f'{rate:.2f}'.replace('.', '_')


def tax_values(code: str, amount: Decimal) -> dict:
    if code == 'none':
        return {'code': code, 'label': 'Без НДС', 'amount': '0.00', 'rate': None}
    if not re.fullmatch(r'inc\d{1,3}_\d{2}', code):
        raise InvoiceInputError('Выберите режим НДС заново.')
    canonical = tax_code(code[3:].replace('_', '.'))
    if canonical != code:
        raise InvoiceInputError('Выберите режим НДС заново.')
    rate = Decimal(code[3:].replace('_', '.'))
    vat = (amount * rate / (100 + rate)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return {'code': code, 'label': f'В том числе НДС {rate.normalize():f}%: {vat:.2f} ₽',
            'amount': f'{vat:.2f}', 'rate': str(rate)}


def build_invoice_snapshot(*, contract, obligation, customer, executor, tax, issued_date):
    """Freeze verified facts. A new invoice is for the current unpaid stage balance."""
    amount = obligation.amount_due - obligation.amount_paid
    if amount <= ZERO or not amount.is_finite():
        raise InvoiceInputError('Этот этап уже оплачен. Новый счёт не требуется.')
    if contract.currency != 'RUB' or obligation.currency != 'RUB':
        raise InvoiceInputError('Счета этого этапа поддерживают только RUB.')
    bank = {key: (executor.bank_details or {}).get(key) for key in ('bank_name', 'account', 'correspondent_account', 'bik')}
    missing = []
    for value, label in [(executor.name, 'наименование исполнителя'), (executor.inn, 'ИНН исполнителя'),
                         (customer.legal_entity_name, 'наименование заказчика'), (customer.inn, 'ИНН заказчика'),
                         (bank.get('bank_name'), 'банк исполнителя')]:
        if not isinstance(value, str) or not value.strip():
            missing.append(label)
    for value, label in [(executor.inn, 'ИНН исполнителя'), (customer.inn, 'ИНН заказчика')]:
        if not isinstance(value, str) or not re.fullmatch(r'\d{10}|\d{12}', value, re.ASCII):
            if label not in missing: missing.append(label)
    for key, length, label in [('account', 20, 'расчётный счёт исполнителя'),
                               ('correspondent_account', 20, 'корреспондентский счёт исполнителя'),
                               ('bik', 9, 'БИК исполнителя')]:
        value = str(bank.get(key) or '').replace(' ', '')
        if not re.fullmatch(r'\d{' + str(length) + '}', value, re.ASCII):
            missing.append(label)
        bank[key] = value
    if missing:
        raise InvoiceInputError('Для счёта проверьте реквизиты: ' + ', '.join(missing) + '. Счёт не создан.')
    def party(obj, name):
        return {key: getattr(obj, key, None) or '' for key in ('inn', 'kpp', 'address', 'signer_name')} | {'name': name}
    return {
        'schema': 1, 'contract_id': contract.id, 'contract_number': contract.contract_number,
        'contract_version': contract.version, 'contract_date': contract.agreement_date.isoformat() if contract.agreement_date else '',
        'obligation_id': obligation.id, 'stage': obligation.stage_name,
        'period_start': obligation.period_start.isoformat() if obligation.period_start else '',
        'period_end': obligation.period_end.isoformat() if obligation.period_end else '',
        'due_date': obligation.due_date.isoformat() if obligation.due_date else '',
        'amount_due': f'{obligation.amount_due:.2f}', 'amount_paid_at_issue': f'{obligation.amount_paid:.2f}',
        'amount': f'{amount:.2f}', 'currency': 'RUB', 'issued_date': issued_date.isoformat(),
        'customer': party(customer, customer.legal_entity_name), 'executor': party(executor, executor.name),
        'bank': bank, 'subject': contract.subject or obligation.stage_name,
        'tax': tax_values(tax, amount),
    }


def snapshot_signature(snapshot):
    return sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()[:20]


def payment_purpose(snapshot):
    return f'Оплата по счёту № {snapshot["number"]} по договору № {snapshot["contract_number"]}'


def invoice_lines(snapshot):
    executor, customer, bank = snapshot['executor'], snapshot['customer'], snapshot['bank']
    return [
        f'СЧЁТ НА ОПЛАТУ № {snapshot["number"]} от {date.fromisoformat(snapshot["issued_date"]):%d.%m.%Y}',
        f'Получатель: {executor["name"]}; ИНН {executor["inn"]}' + (f'; КПП {executor["kpp"]}' if executor['kpp'] else ''),
        f'Адрес получателя: {executor["address"]}' if executor['address'] else '',
        f'Банк получателя: {bank["bank_name"]}',
        f'БИК: {bank["bik"]}    Корреспондентский счёт: {bank["correspondent_account"]}',
        f'Расчётный счёт: {bank["account"]}',
        f'Плательщик: {customer["name"]}; ИНН {customer["inn"]}' + (f'; КПП {customer["kpp"]}' if customer['kpp'] else ''),
        f'Адрес плательщика: {customer["address"]}' if customer['address'] else '',
        f'Основание: договор № {snapshot["contract_number"]}, версия {snapshot["contract_version"]}',
        f'Этап: {snapshot["stage"]}', f'Услуги: {snapshot["subject"]}',
        f'Период: {snapshot["period_start"] or "по условиям договора"} — {snapshot["period_end"] or "по условиям договора"}',
        f'Срок оплаты: {snapshot["due_date"]}' if snapshot['due_date'] else 'Срок оплаты: по условиям договора',
        f'Итого к оплате: {snapshot["amount"]} ₽', snapshot['tax']['label'],
        f'Назначение платежа: {payment_purpose(snapshot)}',
        'Счёт сформирован по подтверждённым данным договора и графика. Выставление счёта не подтверждает поступление оплаты.',
    ]


def render_invoice_docx(snapshot, path: Path):
    """Code-native simple form; never add an invented signature, stamp or tax rate."""
    def element(tag, **attributes):
        return ET.Element(f'{{{W}}}{tag}', {f'{{{W}}}{k}': str(v) for k, v in attributes.items()})
    document = element('document'); body = ET.SubElement(document, f'{{{W}}}body')
    def paragraph(parent, text, bold=False):
        p = ET.SubElement(parent, f'{{{W}}}p'); run = ET.SubElement(p, f'{{{W}}}r')
        if bold:
            properties = ET.SubElement(run, f'{{{W}}}rPr'); ET.SubElement(properties, f'{{{W}}}b')
        t = ET.SubElement(run, f'{{{W}}}t'); t.text = text
    lines = invoice_lines(snapshot)
    for index, line in enumerate(lines[:-4]):
        if line: paragraph(body, line, index == 0)
    table = ET.SubElement(body, f'{{{W}}}tbl')
    props = ET.SubElement(table, f'{{{W}}}tblPr')
    props.append(element('tblW', w=10200, type='dxa'))
    borders = ET.SubElement(props, f'{{{W}}}tblBorders')
    for side in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        borders.append(element(side, val='single', sz=4, color='444444'))
    widths = (400, 4100, 700, 600, 2000, 2400)
    grid = ET.SubElement(table, f'{{{W}}}tblGrid')
    for width in widths:
        grid.append(element('gridCol', w=width))
    for values in [('№', 'Наименование / этап', 'Кол-во', 'Ед.', 'Цена, ₽', 'Сумма, ₽'),
                   ('1', snapshot['subject'] + ' — ' + snapshot['stage'], '1', 'усл.', snapshot['amount'], snapshot['amount'])]:
        row = ET.SubElement(table, f'{{{W}}}tr')
        for value, width in zip(values, widths):
            cell = ET.SubElement(row, f'{{{W}}}tc')
            cell_properties = ET.SubElement(cell, f'{{{W}}}tcPr')
            cell_properties.append(element('tcW', w=width, type='dxa'))
            paragraph(cell, value)
    for index, line in enumerate(lines[-4:]):
        paragraph(body, line, index == 0)
    section = ET.SubElement(body, f'{{{W}}}sectPr'); section.append(element('pgSz', w=11906, h=16838))
    section.append(element('pgMar', top=850, bottom=850, left=850, right=850))
    xml = ET.tostring(document, encoding='utf-8', xml_declaration=True)
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr('_rels/.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr('word/document.xml', xml)
    return path


def generate_invoice_files(snapshot, directory, *, libreoffice_path=None):
    from src.integrations.contract_documents import convert_docx_to_pdf
    directory = Path(directory)
    word = render_invoice_docx(snapshot, directory / 'invoice.docx')
    return word, convert_docx_to_pdf(word, libreoffice_path)


def select_invoice_reference(receipt, invoices, contract_ids=()):
    """Return (matched row, review reason). No match is a contract-only payment."""
    from src.integrations.bank_simulation import mentions_contract
    matches = [row for row in invoices if row.get('number') and mentions_contract(receipt.purpose, row['number'])]
    if len(matches)>1 or re.search(r'\bсч[её]т(?:ам|ами|ах|ов|а)\b', receipt.purpose.casefold()):
        return None, 'ambiguous_invoice'
    if not matches:
        if re.search(r'\bсч[её]т(?:у|а|ом)?\b', receipt.purpose.casefold()):
            return None, 'invoice_not_found'
        return None, None
    invoice = matches[0]
    if invoice['payer_inn'] != receipt.payer_inn:
        return None, 'invoice_payer_mismatch'
    if invoice['currency'] != receipt.currency or invoice['status'] != 'issued':
        return None, 'invoice_not_payable'
    if any(key != invoice['contract_id'] for key in contract_ids):
        return None, 'invoice_contract_conflict'
    if not contract_ids and re.search(r'\bдоговор', receipt.purpose.casefold()):
        return None, 'invoice_contract_conflict'
    return invoice, None
