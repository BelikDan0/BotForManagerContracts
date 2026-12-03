"""Owner-confirmed assignments and work/registry statuses; never payment status."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import ContractCompletion, Contract, ContractService, Project, RegistryContractStatus, User, UserRole, WorkStatus
from src.services.access import active_user_for_update
from src.services.audit import add_audit
from src.services.owner import ActionResult
from src.integrations.registry_presentation import DOCUMENT_STATES, REGISTRY_STATES, overview_status

logger = logging.getLogger(__name__)


class ProjectControlService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    @asynccontextmanager
    async def _transaction(self, telegram_id: int, action: str) -> AsyncIterator[AsyncSession]:
        try:
            async with self.sessions.begin() as session:
                yield session
        except Exception:
            try:
                async with self.sessions.begin() as failed_session:
                    actor = await active_user_for_update(failed_session, telegram_id)
                    add_audit(failed_session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="project_controls", target_id=None, action=action,
                              reason="operation_failed", result="failed")
            except Exception as audit_error:
                logger.error("Project controls failure audit unavailable error=%s", type(audit_error).__name__)
            raise

    async def authorize(self, telegram_id: int, *, private: bool) -> bool:
        """Authorize commands/help before parsing IDs or displaying staff details."""
        async with self._transaction(telegram_id, "open_project_controls") as session:
            actor = await self._actor(session, telegram_id, private, "open_project_controls")
            if actor is None:
                return False
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="project_controls",
                      target_id=None, action="open_project_controls", reason="owner_private_chat", result="success")
            return True

    async def _actor(self, session: AsyncSession, telegram_id: int, private: bool, action: str) -> User | None:
        actor = await active_user_for_update(session, telegram_id)
        if not private or actor is None or actor.role != UserRole.OWNER:
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="project_controls",
                      target_id=None, action=action, reason="owner_private_chat_required", result="denied")
            return None
        return actor

    @staticmethod
    def _result(session: AsyncSession, actor: User, telegram_id: int, action: str,
                entity: str, target_id: int, *, ok: bool, reason: str, message: str) -> ActionResult:
        add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity, target_id=target_id,
                  action=action, reason=reason, result="success" if ok else "denied")
        return ActionResult(ok, message)

    async def set_project_status(self, telegram_id: int, project_id: int, value: str, *, private: bool) -> ActionResult:
        async with self._transaction(telegram_id, "set_project_work_status") as session:
            actor = await self._actor(session, telegram_id, private, "set_project_work_status")
            if actor is None:
                return ActionResult(False, "Доступно только собственнику в личном чате.")
            project = await session.get(Project, project_id, with_for_update=True)
            try:
                status = WorkStatus(value)
            except ValueError:
                status = None
            if project is None or status is None:
                return self._result(session, actor, telegram_id, "set_project_work_status", "projects", project_id,
                                    ok=False, reason="project_or_status_unavailable", message="Проект или статус не найден.")
            previous = project.work_status
            project.work_status = status
            return self._result(session, actor, telegram_id, "set_project_work_status", "projects", project_id,
                                ok=True, reason=f"owner_confirmed:{previous.value}->{status.value}",
                                message=f"Сохранено в БД. Проект ID {project.id}: {status.value}. "
                                        "Статусы отдельных договоров (пауза/архив) сохраняются.")

    async def set_registry_status(self, telegram_id: int, contract_id: int, value: str, *, private: bool) -> ActionResult:
        async with self._transaction(telegram_id, "set_contract_registry_status") as session:
            actor = await self._actor(session, telegram_id, private, "set_contract_registry_status")
            if actor is None:
                return ActionResult(False, "Доступно только собственнику в личном чате.")
            contract = await session.get(Contract, contract_id, with_for_update=True)
            try:
                status = RegistryContractStatus(value)
            except ValueError:
                status = None
            if contract is None or status is None:
                return self._result(session, actor, telegram_id, "set_contract_registry_status", "contracts", contract_id,
                                    ok=False, reason="contract_or_status_unavailable", message="Договор или статус не найден.")
            if status!=RegistryContractStatus.ARCHIVED and await session.get(ContractCompletion,contract.id):
                return self._result(session,actor,telegram_id,"set_contract_registry_status","contracts",contract_id,
                    ok=False,reason="completed_contract",message="Договор полностью завершён. Повторное открытие этим переключателем недоступно.")
            previous = contract.registry_status
            contract.registry_status = status
            project = await session.get(Project, contract.project_id)
            displayed = overview_status(project.work_status.value, status.value) if project else REGISTRY_STATES[status.value]
            explanation = (f" Рабочий статус проекта: {project.work_status.value}."
                           if project and displayed != REGISTRY_STATES[status.value] else "")
            return self._result(session, actor, telegram_id, "set_contract_registry_status", "contracts", contract_id,
                                ok=True, reason=f"owner_confirmed:{previous.value}->{status.value}",
                                message=f"Сохранено в БД. Договор ID {contract.id}: {REGISTRY_STATES[status.value]}. "
                                        f"В сводке: {displayed}.{explanation} "
                                        f"Состояние документа: {DOCUMENT_STATES[contract.status.value]}. Оплата не изменена.")

    async def assign_responsible(self, telegram_id: int, service_id: int, target_id: int | None,
                                 *, private: bool) -> ActionResult:
        async with self._transaction(telegram_id, "assign_service_responsible") as session:
            actor = await self._actor(session, telegram_id, private, "assign_service_responsible")
            if actor is None:
                return ActionResult(False, "Доступно только собственнику в личном чате.")
            identity = (await session.execute(select(ContractService.contract_id, Contract.project_id).join(
                Contract, ContractService.contract_id == Contract.id,
            ).where(ContractService.id == service_id))).first()
            if identity is None:
                return self._result(session, actor, telegram_id, "assign_service_responsible", "contract_services", service_id,
                                    ok=False, reason="service_unavailable", message="Услуга не найдена.")
            # Same project-first order as assign_sales; verify identity after locking.
            project = await session.get(Project, identity.project_id, with_for_update=True)
            if project is None:
                return self._result(session, actor, telegram_id, "assign_service_responsible", "contract_services", service_id,
                                    ok=False, reason="project_unavailable", message="Проект недоступен.")
            target = await session.scalar(select(User).where(User.telegram_id == target_id).with_for_update()) if target_id else None
            record = await session.get(ContractService, service_id, with_for_update=True)
            valid = target_id is None or (target is not None and target.is_active and target.role in {
                UserRole.OWNER, UserRole.PM, UserRole.SALES,
            } and (target.role != UserRole.SALES or project.assigned_sales_id == target.id))
            if record is None or record.contract_id != identity.contract_id or not valid:
                return self._result(session, actor, telegram_id, "assign_service_responsible", "contract_services", service_id,
                                    ok=False, reason="target_or_service_unavailable",
                                    message="Сотрудник недоступен. Продажи можно назначить исполнителем только своего проекта.")
            previous = record.responsible_user_id
            record.responsible_user_id = target.id if target else None
            record.specialist_name = None
            return self._result(session, actor, telegram_id, "assign_service_responsible", "contract_services", service_id,
                                ok=True, reason=f"owner_confirmed:responsible_id:{previous}->{record.responsible_user_id}",
                                message=f"Исполнитель услуги: {target.full_name if target else 'Не назначен'}. Данные появятся в сводке после выгрузки.")

    async def employees(self, telegram_id: int, *, private: bool) -> ActionResult:
        async with self._transaction(telegram_id, "list_employees") as session:
            actor = await self._actor(session, telegram_id, private, "list_employees")
            if actor is None:
                return ActionResult(False, "Доступно только собственнику в личном чате.")
            users = list((await session.scalars(select(User).order_by(User.full_name, User.id).limit(101))).all())
            lines = ["Сотрудники:"]
            for user in users[:100]:
                lines.append(f"{user.full_name} · {user.role.value} · Telegram ID {user.telegram_id}"
                             + (" · отключён" if not user.is_active else ""))
            if len(users) > 100:
                lines.append("Показаны первые 100 сотрудников.")
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="users", target_id=None,
                      action="list_employees", reason="owner_private_chat", result="success")
            return ActionResult(True, "\n".join(lines))

    async def team(self, telegram_id: int, project_id: int, *, private: bool) -> ActionResult:
        async with self._transaction(telegram_id, "project_team") as session:
            actor = await self._actor(session, telegram_id, private, "project_team")
            if actor is None:
                return ActionResult(False, "Доступно только собственнику в личном чате.")
            project = await session.get(Project, project_id, with_for_update=True)
            if project is None:
                return self._result(session, actor, telegram_id, "project_team", "projects", project_id,
                                    ok=False, reason="project_unavailable", message="Проект не найден.")
            manager = await session.get(User, project.assigned_sales_id) if project.assigned_sales_id else None
            lines = [f"Проект ID {project.id}: {project.legal_entity_name}", f"Рабочий статус: {project.work_status.value}",
                     f"Платёжный статус: {project.payment_status.value}",
                     f"Менеджер: {manager.full_name if manager and manager.is_active and manager.role == UserRole.SALES else 'Не назначен'}"]
            records = (await session.execute(select(ContractService, Contract.contract_number).join(
                Contract, ContractService.contract_id == Contract.id,
            ).where(Contract.project_id == project_id).order_by(ContractService.id))).all()
            for service, number in records:
                user = await session.get(User, service.responsible_user_id) if service.responsible_user_id else None
                allowed = user and user.is_active and user.role != UserRole.DISABLED and (
                    user.role != UserRole.SALES or user.id == project.assigned_sales_id)
                lines.append(f"Услуга ID {service.id}, договор №{number}: исполнитель {user.full_name if allowed else 'Не назначен'}")
            if not records:
                lines.append("Услуги ещё не созданы. Для старого договора используйте /contract_finance ID.")
            return self._result(session, actor, telegram_id, "project_team", "projects", project_id,
                                ok=True, reason="owner_private_chat", message="\n".join(lines))
