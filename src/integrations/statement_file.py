"""Bounded bank-file parsing. All identity and money fields are deterministic, never LLM-derived."""
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
import csv
import json
from pathlib import Path
import re
import unicodedata
from zipfile import BadZipFile, ZipFile

MAX_BYTES=10*1024*1024
MAX_ROWS=1000
MAX_EXPANDED=50*1024*1024
ZERO=Decimal('0.00')


class StatementFileError(ValueError):
    pass


def clean(value):
    return ' '.join(unicodedata.normalize('NFC',str(value or '')).split())


def account(value):
    if not isinstance(value,str):
        raise StatementFileError('Номера счетов должны быть текстом из 20 цифр. Числовая ячейка Excel могла потерять точность; экспортируйте исходную выписку в 1С или CSV.')
    value=''.join(value.split())
    if not re.fullmatch(r'[0-9]{20}',value):
        raise StatementFileError('Проверьте номер банковского счёта: нужны 20 цифр.')
    return value


def inn(value):
    if value in (None,'',0,'0'):
        return None
    if not isinstance(value,str):
        raise StatementFileError('ИНН в Excel должен быть текстом, чтобы сохранить исходные цифры.')
    value=''.join(value.split())
    if value and set(value)=={'0'}:
        return None
    if not re.fullmatch(r'[0-9]{10}|[0-9]{12}',value):
        raise StatementFileError('ИНН должен содержать 10 или 12 цифр либо быть пустым.')
    return value


def day(value):
    if isinstance(value,datetime):
        return value.date()
    if isinstance(value,date):
        return value
    for fmt in ('%d.%m.%Y','%Y-%m-%d'):
        try:return datetime.strptime(str(value).strip(),fmt).date()
        except ValueError:pass
    raise StatementFileError('Дата должна иметь формат ДД.ММ.ГГГГ или YYYY-MM-DD.')


def money(value,*,positive=True):
    try:
        if isinstance(value,bool):raise ValueError
        number=Decimal(str(value).replace(' ','').replace('\xa0','').replace('\u202f','').replace(',','.'))
        if not number.is_finite() or abs(number)>Decimal('9999999999999999.99') or number!=number.quantize(Decimal('.01')) or positive and number<=0:
            raise ValueError
        return number.quantize(Decimal('.01'))
    except (ValueError,InvalidOperation):
        raise StatementFileError('Сумма должна быть конечной, в рублях и копейках, без округления лишних знаков.') from None


def document_type(value):
    value=clean(value).casefold().replace('ё','е')
    if not value or len(value)>100:
        raise StatementFileError('Не указан вид банковского документа.')
    return 'payment_order' if value in ('payment_order','платежное поручение') else value


def document_number(value):
    if isinstance(value,bool) or isinstance(value,float) or value is None:
        raise StatementFileError('Проверьте номер платёжного документа: нельзя использовать дробное число или пустое значение.')
    value=clean(value)
    if not value or len(value)>100:
        raise StatementFileError('Не указан номер платёжного документа (до 100 символов).')
    return str(int(value)) if re.fullmatch(r'[0-9]+',value) else value


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


@dataclass(frozen=True)
class StatementEntry:
    account: str
    direction: str
    document_type: str
    document_date: str
    document_number: str
    booking_date: str
    amount: str
    currency: str
    payer_account: str
    payer_inn: str | None
    payer_name: str
    payee_account: str
    payee_inn: str | None
    payee_name: str
    purpose: str
    native_id: str | None
    internal: bool

    @property
    def operation_id(self):
        # The amount, description, row position and file hash are deliberately excluded.
        identity={k:getattr(self,k) for k in ('account','direction','document_type','document_date','document_number','payer_account','payee_account')}
        return 'statement:'+digest(identity)

    @property
    def fingerprint(self):
        values=asdict(self);values.pop('native_id');values.pop('internal')
        return digest(values)

    def serialize(self):
        return asdict(self)

    @classmethod
    def restore(cls,values):
        return cls(**values)


@dataclass(frozen=True)
class ParsedStatement:
    format: str
    account: str
    period_start: str
    period_end: str
    entries: tuple[StatementEntry,...]
    duplicate_rows: int
    unexecuted_rows: int
    other_account_rows: int
    balances_checked: int

    def serialize(self):
        return {**asdict(self),'entries':[r.serialize() for r in self.entries]}


def normalize_row(raw,selected,owned,today):
    payer=account(raw.get('payer_account'));payee=account(raw.get('payee_account'))
    if selected not in (payer,payee):return None
    direction='credit' if payee==selected else 'debit'
    booking=day(raw.get('booking_date'));doc_date=day(raw.get('document_date'))
    if booking>today or doc_date>booking or doc_date.year<2000:
        raise StatementFileError('Дата проведения не может быть будущей или раньше даты платёжного документа; даты должны быть с 2000 года.')
    value=money(raw.get('amount'),positive=False)
    if value<0 and direction=='debit':value=-value
    if value<=0:raise StatementFileError('Поступление должно быть положительным, списание — ненулевым.')
    currency=clean(raw.get('currency') or 'RUB').upper()
    if currency not in ('RUB','RUR','643','810'):
        raise StatementFileError('Импорт выписки сейчас поддерживает только рубли, без пересчёта валют.')
    native=clean(raw.get('operation_id')) or None
    if native and (len(native)>180 or any(ord(c)<32 for c in native)):
        raise StatementFileError('Банковский идентификатор операции слишком длинный или содержит управляющие символы.')
    purpose=clean(raw.get('purpose'))
    payer_name=clean(raw.get('payer_name'));payee_name=clean(raw.get('payee_name'))
    if len(purpose)>1000 or len(payer_name)>255 or len(payee_name)>255:
        raise StatementFileError('Назначение платежа — до 1000 символов, наименование стороны — до 255.')
    return StatementEntry(selected,direction,document_type(raw.get('document_type')),doc_date.isoformat(),
        document_number(raw.get('document_number')),booking.isoformat(),str(value),'RUB',payer,inn(raw.get('payer_inn')),
        payer_name,payee,inn(raw.get('payee_inn')),payee_name,purpose,native,payer in owned and payee in owned)


def decode_text(content,one_c=False):
    encodings=['utf-8-sig','cp1251','cp866']
    for encoding in encodings:
        try:text=content.decode(encoding)
        except UnicodeError:continue
        if '\x00' in text:continue
        if one_c and ('1CClientBankExchange' not in text or not ('РасчСчет' in text or 'СекцияДокумент' in text)):
            continue
        if one_c:
            declared=re.search(r'^Кодировка=(.*)$',text,re.M)
            if declared and declared[1].strip().upper()=='DOS' and encoding!='cp866':continue
        return text
    raise StatementFileError('Не удалось прочитать кодировку выписки. Поддерживаются UTF-8, Windows-1251 и DOS CP866 для 1С.')


def parse_1c(content,selected,owned,today):
    text=decode_text(content,one_c=True)
    lines=[line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0]!='1CClientBankExchange' or lines[-1]!='КонецФайла':
        raise StatementFileError('Ожидается полная выписка 1С: 1CClientBankExchange … КонецФайла. Незавершённый файл не импортируется.')
    header={};header_accounts=[];sections=[];documents=[];section=None;kind=None
    for line in lines[1:-1]:
        if len(line)>12000:raise StatementFileError('В файле слишком длинная строка.')
        if line=='СекцияРасчСчет' or line.startswith('СекцияДокумент='):
            if section is not None:raise StatementFileError('Нарушена вложенность секций выписки 1С.')
            kind='account' if line=='СекцияРасчСчет' else 'document'
            section={} if kind=='account' else {'document_type':line.split('=',1)[1]}
        elif line in ('КонецРасчСчет','КонецДокумента'):
            if section is None or (line=='КонецРасчСчет')!=(kind=='account'):
                raise StatementFileError('Нарушены границы секций выписки 1С.')
            (sections if kind=='account' else documents).append(section)
            section=None;kind=None
        else:
            if '=' not in line:raise StatementFileError('Нераспознанная строка в выписке 1С.')
            key,value=line.split('=',1);key=key.strip();value=value.strip()
            target=section if section is not None else header
            if section is None and key in ('РасчСчет','Документ'):
                if key=='РасчСчет':header_accounts.append(account(value))
                continue
            if key in target and target[key]!=value:
                raise StatementFileError('В одной секции противоречивые повторные реквизиты.')
            target[key]=value
    if section is not None:raise StatementFileError('Секция выписки не завершена.')
    if len(documents)>MAX_ROWS:raise StatementFileError(f'За один файл — до {MAX_ROWS} документов.')
    if header.get('ВерсияФормата') not in ('1.01','1.02','1.03'):
        raise StatementFileError('Поддерживаются текстовые форматы 1С 1.01, 1.02 и 1.03.')
    known=set(header_accounts)
    selected_sections=[]
    for s in sections:
        s['РасчСчет']=account(s.get('РасчСчет'))
        known.add(s['РасчСчет'])
        if s['РасчСчет']==selected:selected_sections.append(s)
    if selected not in known:raise StatementFileError('Выбранного счёта исполнителя нет в заголовке выписки. Выберите соответствующий счёт или другой файл.')
    entries=[];unexecuted=outside=0
    for index,d in enumerate(documents,1):
        try:
            payer=account(d.get('ПлательщикСчет'));payee=account(d.get('ПолучательСчет'))
            if selected not in (payer,payee):outside+=1;continue
            booking=d.get('ДатаПоступило') if payee==selected else d.get('ДатаСписано')
            if not booking:unexecuted+=1;continue
            parts=[value for key,value in sorted(d.items(),key=lambda item:int(re.fullmatch(r'НазначениеПлатежа([0-9]+)',item[0])[1]) if re.fullmatch(r'НазначениеПлатежа[0-9]+',item[0]) else -1)
                if re.fullmatch(r'НазначениеПлатежа[0-9]+',key) and value]
            purpose=d.get('НазначениеПлатежа','')
            joined=' '.join(parts)
            if purpose and joined and clean(purpose)!=clean(joined):raise StatementFileError('Противоречивые строки назначения платежа.')
            raw={'document_type':d['document_type'],'document_number':d.get('Номер'),'document_date':d.get('Дата'),
                'booking_date':booking,'amount':d.get('Сумма'),'currency':d.get('Валюта','RUB'),
                'payer_account':payer,'payer_inn':d.get('ПлательщикИНН'),'payer_name':d.get('Плательщик1') or d.get('Плательщик',''),
                'payee_account':payee,'payee_inn':d.get('ПолучательИНН'),'payee_name':d.get('Получатель1') or d.get('Получатель',''),
                'purpose':purpose or joined,'operation_id':d.get('ИдентификаторОперации') or d.get('ИдентификаторДокумента')}
            entries.append(normalize_row(raw,selected,owned,today))
        except StatementFileError as error:raise StatementFileError(f'Документ {index}: {error}') from None
    periods=[]
    for s in selected_sections or [header]:
        start=day(s.get('ДатаНачала') or header.get('ДатаНачала'))
        end=day(s.get('ДатаКонца') or header.get('ДатаКонца') or start)
        if start>end or end>today:raise StatementFileError('Проверьте период выписки: начало не позже конца, конец не в будущем.')
        periods.append((start,end))
    start=min(a for a,b in periods);end=max(b for a,b in periods)
    if any(not start<=day(e.booking_date)<=end for e in entries):
        raise StatementFileError('Дата проведённой операции выходит за период выписки.')
    return entries,unexecuted,outside,(start,end),selected_sections,periods


ALIASES={
    'document_type':('document_type','вид документа','тип документа'),
    'document_date':('document_date','дата документа','дата платежного поручения'),
    'document_number':('document_number','номер документа','номер платежного поручения'),
    'booking_date':('booking_date','дата операции','дата проведения'),
    'amount':('amount','сумма'), 'currency':('currency','валюта'),
    'payer_account':('payer_account','счет плательщика','расчетный счет плательщика'),
    'payer_inn':('payer_inn','инн плательщика'), 'payer_name':('payer_name','плательщик','наименование плательщика'),
    'payee_account':('payee_account','счет получателя','расчетный счет получателя'),
    'payee_inn':('payee_inn','инн получателя'), 'payee_name':('payee_name','получатель','наименование получателя'),
    'purpose':('purpose','назначение платежа'), 'operation_id':('operation_id','id операции','идентификатор операции'),
    'status':('status','статус'),
}
REQUIRED={'document_type','document_date','document_number','booking_date','amount','currency','payer_account','payee_account','payer_name','payee_name','purpose'}


def table_rows(content,suffix):
    if suffix=='.csv':
        text=decode_text(content)
        first=text.splitlines()[0] if text.splitlines() else ''
        delimiters=[d for d in (';',',','\t') if first.count(d)]
        if not delimiters:raise StatementFileError('В CSV не найдены разделители колонок. Ожидаются ; , или табуляция.')
        delimiter=max(delimiters,key=first.count)
        try:rows=list(csv.reader(StringIO(text,newline=''),delimiter=delimiter,strict=True))
        except csv.Error:raise StatementFileError('CSV повреждён или содержит незавершённые кавычки.') from None
        if len(rows)>MAX_ROWS+1:raise StatementFileError(f'За один CSV — до {MAX_ROWS} операций.')
        return rows
    try:
        with ZipFile(BytesIO(content)) as z:
            members=z.infolist()
            if len(members)>2000 or sum(m.file_size for m in members)>MAX_EXPANDED:
                raise StatementFileError('Превышен допустимый распакованный размер XLSX.')
            if any('vbaproject' in m.filename.lower() or 'externallinks/' in m.filename.lower() for m in members):
                raise StatementFileError('Файлы с макросами или внешними ссылками не принимаются.')
            for m in members:
                if m.filename.endswith('.xml'):
                    value=z.read(m)
                    if b'<!DOCTYPE' in value or b'<!ENTITY' in value:raise StatementFileError('Недопустимая XML-структура в XLSX.')
    except (BadZipFile,KeyError):raise StatementFileError('Повреждённый XLSX-файл.') from None
    try:
        from openpyxl import load_workbook
    except ImportError:raise StatementFileError('Для Excel установите зависимости проекта: openpyxl. Можно использовать 1С TXT или CSV.') from None
    try:
        book=load_workbook(BytesIO(content),read_only=True,data_only=False,keep_links=False)
        populated=[]
        try:
            for sheet in book.worksheets:
                if sheet.max_row and sheet.max_row>MAX_ROWS+1 or sheet.max_column and sheet.max_column>40:
                    raise StatementFileError(f'Таблица должна содержать до {MAX_ROWS} операций и 40 колонок.')
                values=[]
                for cells in sheet.iter_rows():
                    if len(values)>MAX_ROWS:raise StatementFileError('Слишком много строк Excel.')
                    if any(c.data_type=='f' for c in cells):raise StatementFileError('Формулы в банковской таблице не принимаются. Используйте экспорт значений из банка.')
                    row=[c.value for c in cells]
                    if any(v is not None for v in row):values.append(row)
                if values:populated.append(values)
            if len(populated)!=1:raise StatementFileError('В XLSX должна быть ровно одна непустая таблица на одном листе.')
            return populated[0]
        finally:book.close()
    except StatementFileError:raise
    except Exception:raise StatementFileError('Не удалось прочитать структуру XLSX.') from None


def parse_table(content,suffix,selected,owned,today):
    rows=table_rows(content,suffix)
    if not rows:raise StatementFileError('В таблице нет шапки и операций.')
    headers=[clean(v).casefold().replace('ё','е') for v in rows[0]]
    if len(headers)>40 or any(not h for h in headers) or len(set(headers))!=len(headers):
        raise StatementFileError('В шапке есть пустые, повторные или лишние колонки (максимум 40).')
    inverse={alias:key for key,aliases in ALIASES.items() for alias in aliases}
    mapped=[inverse.get(h) for h in headers]
    identified=[h for h in mapped if h]
    if len(identified)!=len(set(identified)):raise StatementFileError('Две колонки обозначают одно и то же поле.')
    missing=sorted(REQUIRED-set(identified))
    if missing:raise StatementFileError('Не хватает колонок: '+', '.join(missing)+'. Используйте экспорт 1С или таблицу по образцу из инструкции.')
    result=[];unexecuted=outside=0
    for index,row in enumerate(rows[1:],2):
        if not any(v not in (None,'') for v in row):continue
        if len(row)!=len(headers):raise StatementFileError(f'Строка {index}: число ячеек отличается от шапки.')
        data={name:value for name,value in zip(mapped,row) if name}
        try:
            status=clean(data.get('status')).casefold().replace('ё','е')
            if status in ('отменен','отклонен','в обработке','не исполнен','pending','cancelled','rejected'):
                unexecuted+=1;continue
            if status not in ('','исполнен','исполнено','проведен','проведено','executed','booked'):
                raise StatementFileError('Неизвестный статус проведения; операция не считается исполненной автоматически.')
            if not clean(data.get('currency')):raise StatementFileError('В табличной выписке нужно явно указать валюту RUB.')
            value=normalize_row(data,selected,owned,today)
            if value is None:outside+=1
            else:result.append(value)
        except StatementFileError as error:raise StatementFileError(f'Строка {index}: {error}') from None
    if not result:raise StatementFileError('В таблице нет проведённых операций по выбранному счёту.')
    dates=[day(e.booking_date) for e in result]
    return result,unexecuted,outside,(min(dates),max(dates)),[],[]


def parse_statement(content,filename,selected_account,*,owned_accounts=(),today=None):
    today=today or date.today();selected=account(selected_account)
    if selected[5:8]!='810':
        raise StatementFileError('Импорт поддерживает только рублёвые банковские счета. Проверьте выбранный счёт.')
    owned={account(a) for a in owned_accounts}|{selected}
    if not isinstance(content,bytes) or not 0<len(content)<=MAX_BYTES:
        raise StatementFileError('Выписка должна быть непустым файлом до 10 МБ.')
    if not isinstance(filename,(str,Path)):raise StatementFileError('Не указано имя файла выписки с расширением TXT, CSV или XLSX.')
    suffix=Path(filename).suffix.lower()
    if suffix=='.txt':
        entries,unexecuted,outside,period,sections,periods=parse_1c(content,selected,owned,today);fmt='1c'
    elif suffix in ('.csv','.xlsx'):
        entries,unexecuted,outside,period,sections,periods=parse_table(content,suffix,selected,owned,today);fmt=suffix[1:]
    else:raise StatementFileError('Пришлите выписку 1С TXT, CSV или XLSX. PDF, сканы и XLS не поддерживаются.')
    unique={};native={};duplicates=0
    for e in entries:
        if e.native_id and e.native_id in native and native[e.native_id]!=e.operation_id:
            raise StatementFileError('Один банковский ID присвоен разным документам. Нужна сверка файла.')
        old=unique.get(e.operation_id)
        if old:
            if old.fingerprint!=e.fingerprint or old.native_id and e.native_id and old.native_id!=e.native_id:
                raise StatementFileError('Один банковский документ повторён с разными реквизитами или идентификаторами. Файл не импортирован.')
            duplicates+=1
            if e.native_id:
                native[e.native_id]=e.operation_id
                if not old.native_id:unique[e.operation_id]=e
            continue
        if e.native_id and e.native_id in native and native[e.native_id]!=e.operation_id:
            raise StatementFileError('Один банковский ID присвоен разным документам. Нужна сверка файла.')
        unique[e.operation_id]=e
        if e.native_id:native[e.native_id]=e.operation_id
    checked=0
    for s,(start,end) in zip(sections,periods):
        if all(s.get(k) not in (None,'') for k in ('НачальныйОстаток','КонечныйОстаток','ВсегоПоступило','ВсегоСписано')):
            opening=money(s['НачальныйОстаток'],positive=False);closing=money(s['КонечныйОстаток'],positive=False)
            incoming=money(s['ВсегоПоступило'],positive=False);outgoing=money(s['ВсегоСписано'],positive=False)
            if incoming<0 or outgoing<0 or opening+incoming-outgoing!=closing:
                raise StatementFileError('Не сходятся остатки и обороты выписки. Импорт остановлен.')
            actual_in=sum((Decimal(e.amount) for e in unique.values() if start<=day(e.booking_date)<=end and e.payee_account==selected),ZERO)
            actual_out=sum((Decimal(e.amount) for e in unique.values() if start<=day(e.booking_date)<=end and e.payer_account==selected),ZERO)
            if actual_in!=incoming or actual_out!=outgoing:raise StatementFileError('Суммы документов не совпадают с оборотами выписки. Файл неполон или содержит противоречия.')
            checked+=1
    return ParsedStatement(fmt,selected,period[0].isoformat(),period[1].isoformat(),tuple(unique.values()),duplicates,unexecuted,outside,checked)
