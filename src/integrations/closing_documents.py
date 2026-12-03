"""Closing service-period facts and printable forms; no payment mutations."""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from src.integrations.bank_simulation import business_today
from src.integrations.invoices import InvoiceInputError, tax_values


class ClosingInputError(InvoiceInputError):
    pass


KINDS={'act':'Акт оказанных услуг','upd':'УПД (статус 2)'}
EVENTS={'work_completed':'Завершён объём работ за период', 'period_closed':'Закрыт расчётный период',
        'owner_confirmed':'Получено подтверждение выполнения'}


@dataclass(frozen=True)
class ClosingPeriod:
    key: str
    start: date
    end: date
    amount: Decimal
    obligation_ids: tuple[int,...]


def closing_periods(contract, obligations):
    """Combine advance and balance for the SAME service period, not two acts."""
    grouped={}
    for row in obligations:
        start=row.period_start or contract.start_date
        end=row.period_end or contract.end_date
        if not isinstance(start,date) or not isinstance(end,date) or start>end:
            raise ClosingInputError('В графике не определён расчётный период. Проверьте даты договора и этапов.')
        if contract.start_date and start<contract.start_date or contract.end_date and end>contract.end_date:
            raise ClosingInputError('Расчётный период графика выходит за срок договора.')
        if row.currency!='RUB' or contract.currency!='RUB':
            raise ClosingInputError('Закрывающие документы этого этапа поддерживают RUB.')
        if row.amount_due<=0:
            continue
        group=grouped.setdefault((start,end),{'amount':Decimal('0.00'),'ids':[]})
        group['amount']+=row.amount_due
        group['ids'].append(row.id)
    periods=[]
    for (start,end),group in sorted(grouped.items()):
        if periods and start<=periods[-1].end:
            raise ClosingInputError('В графике перекрываются расчётные периоды. Нужна сверка, чтобы не закрыть один объём дважды.')
        key=sha256(f'{start.isoformat()}:{end.isoformat()}'.encode()).hexdigest()[:20]
        periods.append(ClosingPeriod(key,start,end,group['amount'],tuple(sorted(group['ids']))))
    return periods


def closing_date(text):
    if isinstance(text,date): return text
    value=text.strip()
    for pattern in ('%d.%m.%Y','%Y-%m-%d'):
        try:return datetime.strptime(value,pattern).date()
        except ValueError:pass
    raise ClosingInputError('Введите дату ДД.ММ.ГГГГ, например 16.11.2026.')


def template_identity(path, kind):
    if not path:return 'builtin-act-v1' if kind=='act' else 'builtin-upd2-demo-v1'
    path=Path(path)
    if path.suffix.lower()!='.docx' or not path.is_file():
        raise ClosingInputError('Не найден DOCX-шаблон закрывающего документа. Проверьте ACT_TEMPLATE_PATH/UPD_TEMPLATE_PATH.')
    return sha256(path.read_bytes()).hexdigest()


def build_closing_snapshot(*, contract, customer, executor, period, kind, event, document_date, tax, services=(), template=''):
    if kind not in KINDS or event not in EVENTS:
        raise ClosingInputError('Выберите тип документа и основание заново.')
    day=closing_date(document_date)
    if day>business_today() or day<period.start:
        raise ClosingInputError('Дата документа должна быть не раньше начала периода и не позже сегодняшней.')
    if event=='period_closed' and day<period.end:
        raise ClosingInputError('Период ещё не закончился. Для досрочного завершения всего объёма выберите «Завершён объём работ».')
    if executor is None:
        raise ClosingInputError('Не сохранено юридическое лицо исполнителя.')
    def party(obj, name, label):
        values={key:getattr(obj,key,None) or '' for key in ('inn','kpp','ogrn','address','signer_name','signer_position')}
        values['name']=name or ''
        missing=[title for key,title in [('name','наименование'),('inn','ИНН'),('address','адрес'),('signer_name','подписант')] if not values[key]]
        if not re.fullmatch(r'\d{10}|\d{12}',values['inn'],re.ASCII) and 'ИНН' not in missing:missing.append('ИНН')
        if missing:raise ClosingInputError(label+': проверьте '+', '.join(missing)+'.')
        return values
    customer_data=party(customer,customer.legal_entity_name,'Заказчик')
    executor_data=party(executor,executor.name,'Исполнитель')
    items=[]
    # Use detailed saved service amounts only when they sum to the selected period.
    if services and sum((Decimal(s['amount']) for s in services),Decimal(0))==period.amount:
        items=[{'name':s['name'],'quantity':'1','unit':'усл.','price':f'{Decimal(s["amount"]):.2f}',
                'amount':f'{Decimal(s["amount"]):.2f}'} for s in services if Decimal(s['amount'])>0]
    if not items:
        items=[{'name':contract.subject or 'Услуги по договору','quantity':'1','unit':'усл.',
                'price':f'{period.amount:.2f}','amount':f'{period.amount:.2f}'}]
    vat=tax_values(tax,period.amount)
    return {'schema':1,'kind':kind,'upd_status':'2' if kind=='upd' else '',
        'contract_id':contract.id,'contract_number':contract.contract_number,'contract_version':contract.version,
        'contract_date':contract.agreement_date.isoformat() if contract.agreement_date else '',
        'scope_key':period.key,'period_start':period.start.isoformat(),'period_end':period.end.isoformat(),
        'obligation_ids':list(period.obligation_ids),'amount':f'{period.amount:.2f}','currency':'RUB',
        'net_amount':f'{period.amount-Decimal(vat["amount"]):.2f}','tax':vat,'items':items,
        'customer':customer_data,'executor':executor_data,'event':event,'document_date':day.isoformat(),
        'early_completion':day<period.end,'template_identity':template or template_identity(None,kind)}


def closing_signature(snapshot):
    return sha256(json.dumps(snapshot,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def closing_lines(snapshot):
    customer,executor=snapshot['customer'],snapshot['executor']
    title=KINDS[snapshot['kind']]
    result=[f'{title} № {snapshot.get("number","будет присвоен после подтверждения")} от {date.fromisoformat(snapshot["document_date"]):%d.%m.%Y}']
    if snapshot['kind']=='upd':
        result+=['Статус 2 — передаточный документ. Не является счётом-фактурой.',
                 'ДЕМОНСТРАЦИОННАЯ ФОРМА УПД' if snapshot['template_identity'].startswith('builtin') else 'Форма по подключённому шаблону.']
    result += [f'Основание: договор № {snapshot["contract_number"]}, версия {snapshot["contract_version"]}',
        f'Расчётный период договора: {snapshot["period_start"]} — {snapshot["period_end"]}',
        f'Исполнитель: {executor["name"]}; ИНН {executor["inn"]}; КПП {executor["kpp"] or "—"}; адрес: {executor["address"]}',
        f'Заказчик: {customer["name"]}; ИНН {customer["inn"]}; КПП {customer["kpp"] or "—"}; адрес: {customer["address"]}',
        f'Событие: {EVENTS[snapshot["event"]]}. Дата выполнения/передачи: {snapshot["document_date"]}']
    if snapshot['early_completion']:result.append('Досрочное завершение всего согласованного объёма расчётного периода подтверждается собственником.')
    result += [f'{item["name"]}: {item["quantity"]} {item["unit"]} × {item["price"]} ₽ = {item["amount"]} ₽' for item in snapshot['items']]
    result += [f'Итого: {snapshot["amount"]} ₽',snapshot['tax']['label'],
        'Услуги по настоящему документу подлежат приёмке сторонами. Создание формы не подтверждает наличие подписей.',
        f'Исполнитель: {executor["signer_position"] or "Должность: ______________"} · {executor["signer_name"]} / Подпись: ______________',
        f'Заказчик: {customer["signer_position"] or "Должность: ______________"} · {customer["signer_name"]} / Подпись: ______________',
        'Дата подписания исполнителем: ______________    Дата подписания заказчиком: ______________']
    return result


def template_values(snapshot):
    values={'closing.number':snapshot['number'],'closing.date':date.fromisoformat(snapshot['document_date']).strftime('%d.%m.%Y'),
        'closing.type':KINDS[snapshot['kind']],'closing.upd_status':snapshot['upd_status'],
        'closing.period_start':snapshot['period_start'],'closing.period_end':snapshot['period_end'],
        'closing.total_amount':snapshot['amount'],'closing.net_amount':snapshot['net_amount'],
        'closing.vat_label':snapshot['tax']['label'],'closing.vat_amount':snapshot['tax']['amount'],
        'closing.event':EVENTS[snapshot['event']],'closing.event_date':snapshot['document_date'],
        'closing.services':'\n'.join(f'{item["name"]} — {item["amount"]} ₽' for item in snapshot['items']),
        'contract.number':snapshot['contract_number'],'contract.date':snapshot['contract_date']}
    for prefix,party in [('client',snapshot['customer']),('executor',snapshot['executor'])]:
        for key,value in party.items():values[f'{prefix}.{key}']=value
    for index,item in enumerate(snapshot['items'],1):
        for key,value in item.items():values[f'item.{index}.{key}']=value
    return {key: value if value else '—' for key,value in values.items()}


def render_closing_docx(snapshot,path):
    W='http://schemas.openxmlformats.org/wordprocessingml/2006/main';ET.register_namespace('w',W)
    document=ET.Element(f'{{{W}}}document');body=ET.SubElement(document,f'{{{W}}}body')
    def paragraph(text,bold=False):
        p=ET.SubElement(body,f'{{{W}}}p');run=ET.SubElement(p,f'{{{W}}}r')
        if bold:ET.SubElement(ET.SubElement(run,f'{{{W}}}rPr'),f'{{{W}}}b')
        ET.SubElement(run,f'{{{W}}}t').text=text
    for index,line in enumerate(closing_lines(snapshot)):paragraph(line,index==0)
    section=ET.SubElement(body,f'{{{W}}}sectPr')
    ET.SubElement(section,f'{{{W}}}pgSz',{f'{{{W}}}w':'11906',f'{{{W}}}h':'16838'})
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with ZipFile(path,'w',ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml','<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr('_rels/.rels','<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr('word/document.xml',ET.tostring(document,encoding='utf-8',xml_declaration=True))
    return path


def validate_closing_template(path):
    """Don't accept an unrelated DOCX that would remain unfilled."""
    from src.integrations.docx_template import PLACEHOLDER
    from src.integrations.template_import import NS,paragraph_text
    fields=set()
    try:
        with ZipFile(path) as archive:
            for name in archive.namelist():
                if name=='word/document.xml' or re.fullmatch(r'word/(?:header|footer)\d+\.xml',name):
                    root=ET.fromstring(archive.read(name))
                    for paragraph in root.findall('.//w:p',NS):
                        fields.update(PLACEHOLDER.findall(paragraph_text(paragraph)))
    except Exception:
        raise ClosingInputError('Не удалось прочитать DOCX-шаблон закрывающего документа.') from None
    required={'closing.number','closing.date','closing.total_amount','closing.period_start','closing.period_end','client.name','executor.name'}
    missing=required-fields
    if not ({'closing.services','item.1.name'} & fields):missing.add('closing.services')
    if missing:
        raise ClosingInputError('В шаблоне закрывающего документа не хватает полей: '+', '.join(sorted(missing)))


def generate_closing_files(snapshot,directory,*,template=None,libreoffice_path=None):
    from src.integrations.contract_documents import convert_docx_to_pdf
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    path=directory/(snapshot['kind']+'.docx')
    if template:
        from src.integrations.docx_template import render_docx_package
        validate_closing_template(template)
        render_docx_package(Path(template),path,template_values(snapshot))
    else:render_closing_docx(snapshot,path)
    return path,convert_docx_to_pdf(path,libreoffice_path)
