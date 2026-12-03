"""PostgreSQL snapshot, outbox state and owner authorization for Sheets export."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import datetime, timezone
from src.integrations.bank_simulation import business_today
from typing import Any

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.integrations.google_sheets_adapter import DEFAULT_COLUMNS
from src.models import (
    AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, Addendum,
    Contract, ContractService, ContractStatus, ContractCompletion, ClosingSubmission, InvoiceAndPayment, Obligation,
    StatementImport, StatementOperation, PaymentAllocation, PaymentRefund, PaymentRefundLine, PaymentRecordStatus, Project, RegistrySyncState, ServiceOffering, UserRole,
)
from src.services.access import active_user_for_update
from src.services.audit import add_audit
from src.services.clients_snapshot import clients_snapshot
from src.services.sheets_sync import (
    RegistrySchemaError, RegistryState, SyncAttempt, SyncFailure, finish_state, is_schema_error,
)


def _state(row: RegistrySyncState) -> RegistryState:
    return RegistryState(**{field.name: getattr(row, field.name) for field in fields(RegistryState)})


class PostgresRegistryRepository:
    """One database and one configured registry, shared by all bot processes."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], engine: AsyncEngine,
                 *, max_attempts: int = 8, overview_enabled: bool = True) -> None:
        self.sessions = sessions
        self.engine = engine
        self.max_attempts = max_attempts
        self.overview_enabled = overview_enabled

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """Translate schema failures only after the failed DB transaction rolls back."""
        try:
            async with self.sessions.begin() as session:
                yield session
        except Exception as error:
            if is_schema_error(error):
                raise RegistrySchemaError() from None
            raise

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[bool]:
        """Keep a transaction advisory lock across HTTP calls, without row locks.

        Closing/crashing the connection releases it. A second connection is used
        for short state transactions, so domain updates remain unblocked.
        """
        async with self.engine.begin() as connection:
            acquired = await connection.scalar(text("SELECT pg_try_advisory_xact_lock(752052, 1)"))
            yield bool(acquired)

    async def claim(self, *, mock: bool) -> SyncAttempt | None:
        now = datetime.now(timezone.utc)
        async with self._transaction() as session:
            row = await session.get(RegistrySyncState, 1, with_for_update=True)
            if row is None:
                raise RegistrySchemaError()
            if row.status == "failed":
                return None
            if row.next_attempt_at is not None and row.next_attempt_at > now:
                return None
            if (row.requested_version <= row.completed_version
                    and row.status != "running" and not (row.status == "mocked" and not mock)):
                return None
            # A 'running' state here is left by a crashed worker: the caller owns
            # the exclusive advisory lock, therefore no old worker can be active.
            row.status = "running"
            row.attempts += 1
            row.last_attempt_at = now
            row.next_attempt_at = None
            attempt = SyncAttempt(row.requested_version, row.attempts)
            add_audit(session, actor=None, actor_telegram_id=None,
                      target_entity="google_registry", target_id=1,
                      action="registry_sync_started", reason=f"version={attempt.version};attempt={attempt.number}",
                      result="running")
        return attempt

    async def finish(self, attempt: SyncAttempt, failure: SyncFailure | None, *, mock: bool) -> None:
        """Commit outcome and its audit together; retain newer queued changes."""
        async with self._transaction() as session:
            row = await session.get(RegistrySyncState, 1, with_for_update=True)
            if row is None:
                raise RegistrySchemaError()
            state = finish_state(_state(row), attempt, now=datetime.now(timezone.utc),
                                 failure=failure, mock=mock, max_attempts=self.max_attempts)
            for field in fields(RegistryState):
                setattr(row, field.name, getattr(state, field.name))
            code = failure.code if failure else "ok"
            add_audit(session, actor=None, actor_telegram_id=None,
                      target_entity="google_registry", target_id=1,
                      action="registry_sync_finished",
                      reason=f"version={attempt.version};mock={int(mock)};code={code};state={state.status}",
                      result="failed" if failure else ("mocked" if mock else "success"))

    async def request_rebuild(self, telegram_id: int, *, private: bool) -> bool:
        """Owner-only explicit rebuild request, committed with its audit."""
        async with self._transaction() as session:
            actor = await active_user_for_update(session, telegram_id)
            allowed = bool(private and actor and actor.role == UserRole.OWNER)
            if allowed:
                row = await session.get(RegistrySyncState, 1, with_for_update=True)
                if row is None:
                    raise RegistrySchemaError()
                row.requested_version += 1
                if row.status != "running":
                    row.status = "pending"
                    row.attempts = 0
                row.next_attempt_at = None
                row.last_error_code = None
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="google_registry", target_id=1,
                      action="registry_rebuild_requested",
                      reason="owner_private_chat" if allowed else "owner_private_chat_required",
                      result="queued" if allowed else "denied")
        return allowed

    async def status(self, telegram_id: int, *, private: bool) -> RegistryState | None:
        """Return sanitized global status only to an active owner in private chat."""
        async with self._transaction() as session:
            actor = await active_user_for_update(session, telegram_id)
            allowed = bool(private and actor and actor.role == UserRole.OWNER)
            result = None
            if allowed:
                row = await session.get(RegistrySyncState, 1)
                if row is None:
                    raise RegistrySchemaError()
                result = _state(row)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="google_registry", target_id=1, action="registry_sync_status",
                      reason="owner_private_chat" if allowed else "owner_private_chat_required",
                      result="success" if allowed else "denied")
        return result

    async def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Read all tabs from one consistent, read-only PostgreSQL snapshot.

        Eligible contracts: signed/history, or owner-confirmed non-demo drafts.
        Projects/services/schedules follow those contracts. Planned accounting
        documents and unconfirmed bank records are excluded. No sheet values
        participate in this query and no DB entity is modified.
        """
        confirmed = select(Contract.id).where(
            or_(
                Contract.status.in_([ContractStatus.SIGNED, ContractStatus.SUPERSEDED]),
                (Contract.status == ContractStatus.DRAFT)
                & Contract.terms_json["confirmed_by"].as_integer().is_not(None)
                & Contract.terms_json["demo"].as_boolean().is_(False),
            ),
            or_(Contract.terms_json["demo"].as_boolean().is_(None),
                Contract.terms_json["demo"].as_boolean().is_(False)),
        )
        document_statuses = [AccountingDocumentStatus.PREPARED, AccountingDocumentStatus.ISSUED,
                             AccountingDocumentStatus.SIGNED, AccountingDocumentStatus.CANCELLED]
        models = {
            "Импорт выписок": StatementImport, "Операции выписок": StatementOperation,
            "Распределение оплат": PaymentAllocation, "Возвраты": PaymentRefund, "Части возвратов": PaymentRefundLine,
            "Допсоглашения": Addendum,
            "Проекты": Project, "Договоры": Contract, "Услуги": ContractService,
            "График оплат": Obligation, "Счета": AccountingDocument,
            "Поступления": InvoiceAndPayment, "Закрывающие документы": AccountingDocument,
        }
        filters = {
            "Импорт выписок": StatementImport.status=="applied",
            "Операции выписок": StatementOperation.import_id.in_(select(StatementImport.id).where(StatementImport.status=="applied")),
            "Распределение оплат": PaymentAllocation.obligation_id.in_(select(Obligation.id).where(Obligation.contract_id.in_(confirmed))),
            "Возвраты": PaymentRefund.approved_by.is_not(None),
            "Части возвратов": PaymentRefundLine.refund_id.in_(select(PaymentRefund.id)),
            "Допсоглашения": Addendum.contract_id.in_(confirmed) & Addendum.approved_by.is_not(None),
            "Проекты": Project.id.in_(select(Contract.project_id).where(Contract.id.in_(confirmed))),
            "Договоры": Contract.id.in_(confirmed),
            "Услуги": ContractService.contract_id.in_(confirmed),
            "График оплат": Obligation.contract_id.in_(confirmed),
            "Счета": AccountingDocument.contract_id.in_(confirmed)
                & (AccountingDocument.document_type == AccountingDocumentType.INVOICE)
                & AccountingDocument.status.in_(document_statuses),
            "Поступления": (InvoiceAndPayment.status.in_((PaymentRecordStatus.CONFIRMED,PaymentRecordStatus.REFUNDED))
                | InvoiceAndPayment.id.in_(select(PaymentRefund.payment_id)))
                & InvoiceAndPayment.payment_date.is_not(None),
            "Закрывающие документы": AccountingDocument.contract_id.in_(confirmed)
                & AccountingDocument.document_type.in_([AccountingDocumentType.ACT, AccountingDocumentType.UPD])
                & AccountingDocument.status.in_(document_statuses),
        }
        result = {}
        async with self._transaction() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            for tab, model in models.items():
                expressions = []
                for field in DEFAULT_COLUMNS[tab]:
                    if tab == "Импорт выписок" and field=="account_suffix":
                        expressions.append(func.right(StatementImport.account,4).label(field))
                    elif tab == "Распределение оплат" and field in {"contract_id","refunded_amount","net_amount"}:
                        from src.services.payment_ledger import allocation_net
                        if field=="contract_id":
                            expression=select(Obligation.contract_id).where(Obligation.id==PaymentAllocation.obligation_id).scalar_subquery()
                        else:
                            expression=allocation_net() if field=="net_amount" else PaymentAllocation.amount-allocation_net()
                        expressions.append(expression.label(field))
                    elif tab == "Части возвратов" and field in {"contract_id","invoice_id"}:
                        expression=select(Obligation.contract_id if field=="contract_id" else PaymentAllocation.invoice_id).select_from(PaymentAllocation)
                        if field=="contract_id":expression=expression.join(Obligation,Obligation.id==PaymentAllocation.obligation_id)
                        expressions.append(expression.where(PaymentAllocation.id==PaymentRefundLine.allocation_id).scalar_subquery().label(field))
                    elif tab == "Поступления" and field in {"refunded_amount","net_received"}:
                        refunded=select(func.coalesce(func.sum(PaymentRefund.amount),0)).where(
                            PaymentRefund.payment_id==InvoiceAndPayment.id).correlate(InvoiceAndPayment).scalar_subquery()
                        expressions.append((refunded if field=="refunded_amount" else InvoiceAndPayment.amount-refunded).label(field))
                    elif tab == "Допсоглашения" and field == "number":
                        expressions.append(Addendum.snapshot_json["number"].as_string().label(field))
                    elif tab == "Услуги" and field in {"service_name", "direction"}:
                        expressions.append((ServiceOffering.name if field == "service_name" else ServiceOffering.direction).label(field))
                    elif tab == "График оплат" and field == "amount_remaining":
                        expressions.append((Obligation.amount_due - Obligation.amount_paid).label(field))
                    elif tab == "График оплат" and field == "amount_overdue":
                        expressions.append(case((Obligation.due_date < business_today(),
                            Obligation.amount_due - Obligation.amount_paid), else_=0).label(field))
                    elif tab == "Поступления" and field in {"purpose", "excess_amount", "contract_id"}:
                        key = {"purpose": "purpose", "excess_amount": "excess", "contract_id": "contract_id"}[field]
                        expressions.append(InvoiceAndPayment.distribution_json[key].as_string().label(field))
                    elif tab == "Договоры" and field == "completed_at":
                        expressions.append(select(ContractCompletion.closed_at).where(
                            ContractCompletion.contract_id==Contract.id).scalar_subquery().label(field))
                    elif tab == "Закрывающие документы" and field in {"signed_date", "signed_submission_id"}:
                        expressions.append(select(ClosingSubmission.signed_date if field=="signed_date" else ClosingSubmission.id).where(
                            ClosingSubmission.document_id==AccountingDocument.id,ClosingSubmission.status=='accepted').scalar_subquery().label(field))
                    elif tab == "Закрывающие документы" and field in {"period_end", "basis_event", "upd_status"}:
                        key = "event" if field == "basis_event" else field
                        expressions.append(AccountingDocument.snapshot_json[key].as_string().label(field))
                    else:
                        expressions.append(getattr(model, field))
                query = select(*expressions).where(
                    filters[tab],
                ).order_by(model.id)
                if tab == "Услуги":
                    query = query.join(ServiceOffering, ContractService.service_offering_id == ServiceOffering.id)
                result[tab] = [dict(row) for row in (await session.execute(query)).mappings().all()]
            if self.overview_enabled:
                result.update(await clients_snapshot(session, confirmed))
        return result
