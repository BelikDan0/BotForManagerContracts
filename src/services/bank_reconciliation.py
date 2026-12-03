"""Show file coverage separately from the automatic provider's check time."""
from zoneinfo import ZoneInfo
from sqlalchemy import select
from src.models import BankPollState,StatementImport


def stamp(value):
    return value.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК') if value else 'не выполнялась'


async def reconciliation_lines(session,agency_id=None):
    state=await session.get(BankPollState,1)
    lines=[f'Последняя автосверка (тестовый банк): {stamp(state.last_success_at if state else None)}.']
    if state and state.error_code:lines.append('Автосверка тестового банка недоступна; её последние данные могут быть устаревшими.')
    query=select(StatementImport).where(StatementImport.status=='applied')
    if agency_id is not None:query=query.where(StatementImport.agency_id==agency_id)
    latest=await session.scalar(query.order_by(StatementImport.applied_at.desc(),StatementImport.id.desc()).limit(1))
    if latest:
        lines.append(f'Последний импорт файла: {stamp(latest.applied_at)}; период файла {latest.period_start:%d.%m.%Y} — {latest.period_end:%d.%m.%Y}. '
            'Это загруженные данные за указанный период, а не запрос текущего состояния банка.')
    else:lines.append('Подтверждённой файловой выписки'+(' по этому исполнителю' if agency_id is not None else '')+' пока нет.')
    return lines
