"""Read bank statements separately from posting bank-side test operations."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import text

from src.integrations.bank_statement import BankUnavailable, MockStatementProvider
from src.models import BankPollState, DemoBankAccount
from src.services.audit import add_audit

logger = logging.getLogger(__name__)


class BankStatementWorker:
    def __init__(self, sessions, accounting, *, provider=None, poll_seconds=10, page_size=100):
        self.sessions, self.accounting = sessions, accounting
        self.provider = provider or MockStatementProvider(sessions)
        self.poll_seconds, self.page_size = poll_seconds, page_size

    async def run_once(self, *, force=False):
        if not self.accounting.enabled:
            return False
        try:
            async with self.sessions.begin() as session:
                # Shared with all bank-side postings: sequential IDs have committed
                # before a statement cursor can move past them, including multi-process use.
                if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 3)')):
                    return False
                account = await session.get(DemoBankAccount, 1)
                state = await session.get(BankPollState, 1, with_for_update=True)
                now = datetime.now(timezone.utc)
                if not force and (not account.auto_poll or (state.next_attempt_at and state.next_attempt_at > now)):
                    return False
                state.last_attempt_at = now
                try:
                    page = await self.provider.statement(state.cursor, self.page_size)
                except BankUnavailable:
                    self.failure(state, now, 'bank_unavailable')
                    self.audit(session, 'bank_statement_failed', 'bank_unavailable', 'failed')
                    return False
                for receipt in page.operations:
                    receipt.validate()
                    # No demo contract hint: match only the bank's payer and purpose.
                    await self.accounting.ingest(session, None, receipt)
                state.cursor = page.cursor
                state.last_balance, state.last_success_at = page.balance, now
                state.error_code, state.attempts = None, 0
                state.next_attempt_at = now + timedelta(seconds=0 if page.has_more else self.poll_seconds)
                self.audit(session, 'bank_statement_read', f'operations={len(page.operations)};more={int(page.has_more)}', 'success')
                return page.has_more
        except Exception as error:
            # Failed pages roll back every accounting change and the cursor.
            # Bank ledger entries remain available for the next attempt.
            logger.error('Bank statement poll failed error=%s', type(error).__name__)
            async with self.sessions.begin() as session:
                await session.execute(text('SELECT pg_advisory_xact_lock(752052, 3)'))
                state = await session.get(BankPollState, 1, with_for_update=True)
                self.failure(state, datetime.now(timezone.utc), 'bank_processing_failed')
                self.audit(session, 'bank_statement_failed', 'bank_processing_failed', 'failed')
            return False

    def failure(self, state, now, code):
        state.last_attempt_at, state.error_code = now, code
        state.attempts += 1
        state.next_attempt_at = now + timedelta(seconds=min(300, self.poll_seconds * 2 ** min(state.attempts, 8)))

    def audit(self, session, action, reason, result):
        add_audit(session, actor=None, actor_telegram_id=None, target_entity='bank_poll_state',
                  target_id=1, action=action, reason=reason, result=result)

    async def run(self, stop):
        while not stop.is_set():
            try:
                more = await self.run_once()
            except Exception as error:
                logger.error('Bank poll worker error=%s', type(error).__name__)
                more = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=.2 if more else 1)
            except TimeoutError:
                pass
