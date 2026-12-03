"""Provider contract, independent of Telegram and contract accounting.

These are internal normalized DTOs, not a claim of T-API wire compatibility.
A future HTTP provider will translate T-API responses into these DTOs.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from src.integrations.bank_simulation import Receipt, ZERO


class BankUnavailable(Exception):
    pass


@dataclass(frozen=True)
class StatementPage:
    operations: tuple[Receipt, ...]
    cursor: str
    has_more: bool
    balance: Decimal


class StatementProvider(Protocol):
    async def statement(self, cursor: str, limit: int) -> StatementPage: ...


def page_from_ledger(rows, cursor: str, limit: int, balance: Decimal) -> StatementPage:
    """Monotonic ledger ID, not payment date: late/backdated receipts are retained."""
    if limit < 1 or not cursor.isascii() or not cursor.isdigit():
        raise ValueError('Invalid statement cursor/page size')
    eligible = sorted((r for r in rows if r.id > int(cursor)), key=lambda r: r.id)
    selected = eligible[:limit]
    operations = tuple(Receipt(r.operation_id, r.payer_name, r.payer_inn, r.amount,
                               r.payment_date, r.purpose, r.currency) for r in selected)
    return StatementPage(operations, str(selected[-1].id) if selected else cursor,
                         len(eligible) > limit, balance)


class MockStatementProvider:
    """Read the bank's ledger via a separate session, never from accounting rows."""
    def __init__(self, sessions):
        self.sessions = sessions

    async def statement(self, cursor: str, limit: int = 100) -> StatementPage:
        from sqlalchemy import func, select, text
        from src.models import DemoBankAccount, DemoBankOperation
        if not cursor.isascii() or not cursor.isdigit() or limit < 1:
            raise ValueError('Invalid statement cursor/page size')
        async with self.sessions.begin() as session:
            await session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            account = await session.get(DemoBankAccount, 1)
            if account is None or not account.is_online:
                raise BankUnavailable('demo_bank_unavailable')
            balance = await session.scalar(select(func.coalesce(func.sum(DemoBankOperation.amount), ZERO)).where(
                DemoBankOperation.account_id == account.id))
            rows = (await session.scalars(select(DemoBankOperation).where(
                DemoBankOperation.account_id == account.id, DemoBankOperation.id > int(cursor)
            ).order_by(DemoBankOperation.id).limit(limit + 1))).all()
            return page_from_ledger(rows, cursor, limit, balance)
