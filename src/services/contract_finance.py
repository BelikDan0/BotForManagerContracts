"""Persist confirmed services and obligations together with contract/audit."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.integrations.contract_terms import ContractInputError, ContractTerms
from src.integrations.financial_plan import FinancialPlan, build_financial_plan
from src.models import (
    ContractCompletion, BillingType, Contract, ContractService, Direction, Obligation, ObligationStatus,
    ServiceOffering, User, UserRole,
)
from src.services.access import active_user_for_update
from src.services.audit import add_audit


async def persist_financial_plan(
    session: AsyncSession, contract: Contract, plan: FinancialPlan, *, direction: Direction,
    actor: User, telegram_id: int,
) -> tuple[int, int]:
    """Insert missing rows; never replace amounts/dates on an existing obligation.

    Caller must own the contract row lock (or be creating it in this transaction).
    The shared service catalog uses ON CONFLICT to support different owners.
    """
    obligations = list((await session.scalars(select(Obligation).where(
        Obligation.contract_id == contract.id,
    ).with_for_update())).all())
    if any(not item.source_key for item in obligations):
        raise ContractInputError("У договора уже есть обязательства без ключей графика. Нужна ручная сверка, чтобы не начислить оплату дважды.")
    by_key = {item.source_key: item for item in obligations}
    expected_keys = {payment.key for payment in plan.payments}
    if set(by_key) - expected_keys:
        raise ContractInputError("Сохранённый график отличается от условий. Автоматическая замена начислений запрещена.")
    for payment in plan.payments:
        existing = by_key.get(payment.key)
        if existing is not None and (
            existing.amount_due != payment.amount or existing.currency != contract.currency
            or existing.period_start != payment.period_start or existing.period_end != payment.period_end
            or existing.due_event != payment.due_event or existing.due_offset_days != payment.offset_days
            or existing.due_day_type != payment.day_type
            or (payment.due_date is not None and existing.due_date != payment.due_date)
        ):
            raise ContractInputError("Сохранённое обязательство отличается от подтверждённого плана. Проверьте изменения вручную.")
    services_created = payments_created = 0
    expected_services = {service.name for service in plan.services}
    existing_catalog = (await session.execute(select(ServiceOffering.name, ServiceOffering.direction).join(
        ContractService, ContractService.service_offering_id == ServiceOffering.id,
    ).where(ContractService.contract_id == contract.id))).all()
    if any(name not in expected_services or saved_direction != direction for name, saved_direction in existing_catalog):
        raise ContractInputError("Сохранённые услуги отличаются от плана. Нужна сверка, чтобы не создать повторное начисление.")
    for service in plan.services:
        offering_id = await session.scalar(insert(ServiceOffering).values(
            direction=direction, name=service.name, default_billing_type=BillingType(service.billing_type),
        ).on_conflict_do_nothing(index_elements=[ServiceOffering.direction, ServiceOffering.name]).returning(ServiceOffering.id))
        if offering_id is None:
            offering_id = await session.scalar(select(ServiceOffering.id).where(
                ServiceOffering.direction == direction, ServiceOffering.name == service.name,
            ))
        else:
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="service_offerings", target_id=offering_id, action="create_service_offering",
                      reason="owner_confirmed_contract", result="success")
        existing = await session.scalar(select(ContractService).where(
            ContractService.contract_id == contract.id, ContractService.service_offering_id == offering_id,
        ).with_for_update())
        if existing is not None:
            if (existing.amount != service.amount or existing.currency != contract.currency
                    or existing.billing_type != BillingType(service.billing_type)
                    or existing.scope_json != dict(service.scope)):
                raise ContractInputError("Стоимость сохранённой услуги отличается от условий. Требуется проверка собственника.")
            continue
        record = ContractService(
            contract_id=contract.id, service_offering_id=offering_id,
            amount=service.amount, currency=contract.currency, billing_type=BillingType(service.billing_type),
            scope_json=dict(service.scope),
        )
        session.add(record)
        await session.flush()
        services_created += 1
        add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                  target_entity="contract_services", target_id=record.id, action="create_contract_service",
                  reason="owner_confirmed_contract", result="success")
    for payment in plan.payments:
        if payment.key in by_key:
            continue
        record = Obligation(
            contract_id=contract.id, source_key=payment.key, stage_name=payment.name,
            amount_due=payment.amount, amount_paid=Decimal("0.00"), currency=contract.currency,
            due_date=payment.due_date, due_event=payment.due_event,
            due_offset_days=payment.offset_days, due_day_type=payment.day_type,
            period_start=payment.period_start, period_end=payment.period_end,
            status=ObligationStatus.PENDING,
        )
        session.add(record)
        await session.flush()
        payments_created += 1
        add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                  target_entity="obligations", target_id=record.id, action="create_obligation",
                  reason="owner_confirmed_contract", result="success")
    return services_created, payments_created


def saved_financial_plan(contract: Contract) -> FinancialPlan:
    """Restore previously confirmed terms; not a new interpretation of a PDF."""
    snapshot = contract.terms_json or {}
    if snapshot.get("applied_addendum_id"):
        raise ContractInputError("График изменён допсоглашением. Восстановление исходного плана заблокировано.")
    if snapshot.get("demo") is not False or not snapshot.get("confirmed_by"):
        raise ContractInputError("Нужен договор с подтверждёнными условиями и подключённым шаблоном.")
    try:
        terms = ContractTerms(
            number=contract.contract_number, agreement_date=contract.agreement_date,
            start_date=contract.start_date, end_date=contract.end_date,
            services=contract.subject, amount=contract.total_amount,
            billing_type=snapshot["billing_type"], payment_terms=snapshot["payment_terms"],
        )
        if not all(isinstance(value, date) for value in (terms.agreement_date, terms.start_date, terms.end_date)):
            raise ValueError
        return build_financial_plan(terms, snapshot.get("template_profile") or snapshot.get("template_kind"),
                                    details=snapshot.get("template_details"),
                                    explicit_schedule=snapshot.get("explicit_payment_schedule"))
    except (TypeError, KeyError, ValueError):
        raise ContractInputError("В сохранённом договоре не хватает проверенных данных для графика. Уточните условия вручную.") from None


class ContractFinanceService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def populate(self, telegram_id: int, contract_id: int) -> str:
        """Owner-only idempotent repair for contracts created before this feature."""
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                allowed = actor is not None and actor.role == UserRole.OWNER
                if not allowed:
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="contracts", target_id=contract_id, action="populate_contract_finance",
                              reason="owner_required", result="denied")
                    return "Операция доступна только собственнику."
                contract = await session.scalar(select(Contract).where(Contract.id == contract_id).with_for_update())
                if contract is None:
                    raise ContractInputError("Договор не найден.")
                if await session.get(ContractCompletion,contract.id):
                    raise ContractInputError("Договор завершён. Пополнение графика заблокировано.")
                plan = saved_financial_plan(contract)
                services, payments = await persist_financial_plan(
                    session, contract, plan, direction=Direction(contract.terms_json["direction"]),
                    actor=actor, telegram_id=telegram_id,
                )
                add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                          target_entity="contracts", target_id=contract.id, action="populate_contract_finance",
                          reason=f"services={services};obligations={payments}", result="success")
            return (f"Добавлено услуг: {services}; обязательств: {payments}.\n"
                    "Сохранённые оплаты и рассчитанные даты не изменялись. "
                    "Данные появятся в Sheets после фоновой выгрузки; результат: /registry_status.")
        except Exception:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                          target_entity="contracts", target_id=contract_id, action="populate_contract_finance",
                          reason="financial_plan_not_saved", result="failed")
            raise
