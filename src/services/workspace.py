"""Scoped manager workspace. Every screen rechecks the current user and project."""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo
import logging

from sqlalchemy import and_, or_, select

from src.models import (
    AccountingDocument, AuditLog, Brand, Contract, ContractService, ContractStatus, Obligation, Project,
    ServiceOffering, User, UserRole, DocumentRequest, SignedSubmission, DocumentArchiveJob,
)
from src.integrations.bank_simulation import business_today
from src.integrations.financial_plan import DAY_LABELS, EVENT_LABELS
from src.integrations.registry_presentation import DOCUMENT_STATES, REGISTRY_STATES, overview_status
from src.services.access import active_user_for_update, visible_projects
from src.services.audit import add_audit

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Screen:
    text: str
    buttons: tuple[tuple[str, str], ...] = ()


def amount(value, currency="RUB"):
    return f"{value:,.2f}".replace(",", " ") + " " + currency


def day(value):
    return value.strftime("%d.%m.%Y") if isinstance(value, date) else "не указан"


class WorkspaceService:
    PAGE_SIZE = 8

    def __init__(self, sessions):
        self.sessions = sessions

    @asynccontextmanager
    async def _read(self, telegram_id, private, action, entity="workspace", target_id=None, *, owner=False):
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                allowed = private and actor is not None and actor.role in (
                    (UserRole.OWNER,) if owner else (UserRole.OWNER, UserRole.PM, UserRole.SALES)
                )
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity,
                          target_id=target_id, action=action,
                          reason="private_staff" if allowed else "insufficient_access",
                          result="allowed" if allowed else "denied")
                yield session, actor if allowed else None
        except Exception as error:
            logger.error("Workspace action=%s error=%s", action, type(error).__name__)
            try:
                async with self.sessions.begin() as session:
                    actor = await active_user_for_update(session, telegram_id)
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity,
                              target_id=target_id, action=action, reason="operation_failed", result="failed")
            except Exception as audit_error:
                logger.error("Workspace failure audit unavailable error=%s", type(audit_error).__name__)
            raise RuntimeError("Рабочее место временно недоступно.") from None

    @staticmethod
    def _scope(actor):
        return Project.id.in_(visible_projects(actor).with_only_columns(Project.id))

    @staticmethod
    def _missing():
        return Screen("Объект не найден среди доступных вам данных.", (("К списку клиентов", "home"),))

    @staticmethod
    def _denied():
        return Screen("Доступ запрещён. Откройте личный чат с ботом.")

    @staticmethod
    def _page(page):
        if isinstance(page, bool) or not isinstance(page, int) or not 0 <= page <= 10000:
            raise ValueError("Некорректная страница")

    @staticmethod
    def _not_found(session, actor, telegram_id, entity, target_id):
        add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity=entity,
                  target_id=target_id, action="workspace_object", reason="not_found_or_forbidden", result="denied")

    def _pages(self, buttons, page, has_more, prefix):
        if page:
            buttons.append(("← Назад", f"{prefix}:{page - 1}"))
        if has_more:
            buttons.append(("Далее →", f"{prefix}:{page + 1}"))

    async def clients(self, telegram_id, *, private, page=0, search=""):
        self._page(page)
        search = search.strip()[:100]
        async with self._read(telegram_id, private, "workspace_clients") as (session, actor):
            if actor is None:
                return self._denied()
            stmt = select(Project, Brand.name).select_from(Project).join(Brand).where(self._scope(actor))
            if search:
                literal = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                stmt = stmt.where(or_(Project.legal_entity_name.ilike(f"%{literal}%", escape="\\"),
                                      Brand.name.ilike(f"%{literal}%", escape="\\"), Project.inn == search))
            rows = (await session.execute(stmt.order_by(Project.id).offset(page * self.PAGE_SIZE)
                                          .limit(self.PAGE_SIZE + 1).with_for_update(of=Project))).all()
            title = "Мои клиенты" if actor.role == UserRole.SALES else "Клиенты"
            lines, buttons = [title + (f" · поиск: {search}" if search else "")], []
            for project, brand in rows[:self.PAGE_SIZE]:
                lines.append(f"{brand} · {project.legal_entity_name}\nИНН {project.inn} · {project.work_status.value}")
                buttons.append((f"{brand} · {project.legal_entity_name}"[:60], f"project:{project.id}:0"))
            if not rows:
                lines.append("Клиенты не найдены." if search else "Доступных клиентов пока нет. Собственник назначает менеджера в карточке клиента.")
            self._pages(buttons, page, len(rows) > self.PAGE_SIZE, "clients")
            buttons.extend((("Найти по названию или ИНН", "search"), ("Все доступные клиенты", "home")))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def project(self, telegram_id, project_id, *, private, page=0):
        self._page(page)
        async with self._read(telegram_id, private, "workspace_project", "projects", project_id) as (session, actor):
            if actor is None:
                return self._denied()
            row = (await session.execute(select(Project, Brand.name, User.full_name).select_from(Project).join(Brand)
                .outerjoin(User, and_(User.id == Project.assigned_sales_id, User.is_active, User.role == UserRole.SALES))
                .where(Project.id == project_id, self._scope(actor)).with_for_update(of=Project))).first()
            if row is None:
                self._not_found(session, actor, telegram_id, "projects", project_id)
                return self._missing()
            project, brand, manager = row
            contracts = list((await session.scalars(select(Contract).join(Project)
                .where(Contract.project_id == project_id, self._scope(actor))
                .order_by(Contract.id.desc()).offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all())
            lines = [f"{brand}\n{project.legal_entity_name}\nИНН: {project.inn}",
                     f"Работа: {project.work_status.value}\nОплата: {project.payment_status.value}\nМенеджер: {manager or 'Не назначен'}",
                     "Договоры:"]
            buttons = []
            for contract in contracts[:self.PAGE_SIZE]:
                lines.append(f"№ {contract.contract_number} · {DOCUMENT_STATES[contract.status.value]} · {amount(contract.total_amount, contract.currency)}")
                buttons.append((f"№ {contract.contract_number} · {contract.subject or 'Договор'}"[:60], f"contract:{contract.id}"))
            if not contracts:
                lines.append("Договоров пока нет.")
            self._pages(buttons, page, len(contracts) > self.PAGE_SIZE, f"project:{project_id}")
            if actor.role == UserRole.OWNER:
                buttons.append(("Назначить менеджера", f"managers:{project_id}:0"))
            buttons.append(("К списку клиентов", "home"))
            lines.append(f"ID проекта: {project.id}")
            return Screen("\n\n".join(lines), tuple(buttons))

    async def _contract(self, session, actor, contract_id):
        return (await session.execute(select(Contract, Project, Brand.name).select_from(Contract).join(Project).join(Brand)
            .where(Contract.id == contract_id, self._scope(actor)).with_for_update(of=(Project, Contract)))).first()

    async def contract(self, telegram_id, contract_id, *, private):
        async with self._read(telegram_id, private, "workspace_contract", "contracts", contract_id) as (session, actor):
            if actor is None:
                return self._denied()
            row = await self._contract(session, actor, contract_id)
            if row is None:
                self._not_found(session, actor, telegram_id, "contracts", contract_id)
                return self._missing()
            contract, project, brand = row
            manager_name = await session.scalar(select(User.full_name).where(
                User.id == project.assigned_sales_id, User.is_active, User.role == UserRole.SALES,
            )) if project.assigned_sales_id else None
            services = (await session.execute(select(ContractService, ServiceOffering.name, User.full_name).select_from(ContractService)
                .join(ServiceOffering).join(Contract).join(Project)
                .outerjoin(User, and_(User.id == ContractService.responsible_user_id, User.is_active,
                                     User.role != UserRole.DISABLED,
                                     or_(User.role != UserRole.SALES, User.id == Project.assigned_sales_id)))
                .where(ContractService.contract_id == contract_id, self._scope(actor))
                .order_by(ContractService.id))).all()
            lines = [f"Договор № {contract.contract_number} · версия {contract.version}",
                     f"{brand} · {project.legal_entity_name}",
                     f"Статус работы: {overview_status(project.work_status.value, contract.registry_status.value)}\n"
                     f"Состояние документа: {DOCUMENT_STATES[contract.status.value]}\nОплата проекта: {project.payment_status.value}",
                     f"Менеджер: {manager_name or 'Не назначен'}",
                     f"Стоимость: {amount(contract.total_amount, contract.currency)}\nДата договора: {day(contract.agreement_date)}\n"
                     f"Срок: {day(contract.start_date)} — {day(contract.end_date)}"]
            buttons = []
            for service, name, responsible in services:
                lines.append(f"{name}: {amount(service.amount, service.currency)}\nИсполнитель: {responsible or 'Не назначен'} · ID услуги {service.id}")
                if actor.role == UserRole.OWNER:
                    buttons.append((f"Исполнитель: {name}"[:60], f"specialists:{service.id}:0"))
            if contract.status == ContractStatus.DRAFT:
                buttons.extend((("Скачать Word", f"file:{contract_id}:docx"), ("Скачать PDF", f"file:{contract_id}:pdf")))
            else:
                lines.append("Подписанные файлы выдаются по отдельному разрешению собственника.")
            buttons.extend((("График оплат", f"schedule:{contract_id}:0"), ("История", f"history:{contract_id}:0")))
            buttons.append(("Счета на оплату", f"bill:list:{contract_id}:0"))
            buttons.append(("Напоминания", f"remind:{contract_id}"))
            buttons.append(("Допсоглашения", f"add:list:{contract_id}"))
            buttons.append(("Акты и УПД", f"closing:list:{contract_id}:0"))
            buttons.append(("Завершение договора", f"closing:finish:{contract_id}"))
            buttons.append(("Оформление и подписанный экземпляр", f"flow:documents:{contract_id}"))
            if actor.role == UserRole.OWNER:
                buttons.append(("Платежи и возвраты", f"settle:list:{contract_id}:0"))
                buttons.append(("Назначить менеджера клиента", f"managers:{project.id}:0"))
                buttons.append(("Изменить статус работы", f"statuses:{contract_id}"))
                if contract.status == ContractStatus.SIGNED:
                    buttons.append(("Симулятор банка (демо)", f"bank:menu:{contract_id}"))
            buttons.append(("К клиенту", f"project:{project.id}:0"))
            lines.append(f"ID проекта: {project.id} · ID договора: {contract.id}")
            return Screen("\n\n".join(lines), tuple(buttons))

    async def schedule(self, telegram_id, contract_id, *, private, page=0):
        self._page(page)
        async with self._read(telegram_id, private, "workspace_schedule", "contracts", contract_id) as (session, actor):
            if actor is None:
                return self._denied()
            row = await self._contract(session, actor, contract_id)
            if row is None:
                self._not_found(session, actor, telegram_id, "contracts", contract_id)
                return self._missing()
            contract = row[0]
            records = list((await session.scalars(select(Obligation).join(Contract).join(Project)
                .where(Obligation.contract_id == contract_id, self._scope(actor))
                .order_by(Obligation.id).offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all())
            lines = [f"График оплат · договор № {contract.contract_number}"]
            if contract.status == ContractStatus.DRAFT:
                lines.append("План по черновику: подписание и выставление счёта ещё не подтверждены.")
            for item in records[:self.PAGE_SIZE]:
                due = day(item.due_date) if item.due_date else (
                    f"{EVENT_LABELS.get(item.due_event, 'событие по договору')} + {item.due_offset_days or 0} {DAY_LABELS.get(item.due_day_type, 'дней')}")
                lines.append(f"{item.stage_name}\nСрок: {due}\nНачислено: {amount(item.amount_due, item.currency)}\n"
                             f"Оплачено: {amount(item.amount_paid, item.currency)}\nОстаток: {amount(item.amount_due - item.amount_paid, item.currency)}\n"
                             f"Просрочено: {amount(max(0, item.amount_due - item.amount_paid) if item.due_date and item.due_date < business_today() else 0, item.currency)}")
            if not records:
                lines.append("График ещё не сохранён.")
            buttons = []
            self._pages(buttons, page, len(records) > self.PAGE_SIZE, f"schedule:{contract_id}")
            buttons.append(("К договору", f"contract:{contract_id}"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def history(self, telegram_id, contract_id, *, private, page=0):
        self._page(page)
        async with self._read(telegram_id, private, "workspace_history", "contracts", contract_id) as (session, actor):
            if actor is None:
                return self._denied()
            row = await self._contract(session, actor, contract_id)
            if row is None:
                self._not_found(session, actor, telegram_id, "contracts", contract_id)
                return self._missing()
            # Include document decisions and archival, scoped to this contract.
            related = or_(and_(AuditLog.target_entity == "contracts", AuditLog.target_id == Contract.id),
                and_(AuditLog.target_entity == "signed_submissions", AuditLog.target_id.in_(
                    select(SignedSubmission.id).where(SignedSubmission.contract_id == contract_id))),
                and_(AuditLog.target_entity == "document_requests", AuditLog.target_id.in_(
                    select(DocumentRequest.id).where(DocumentRequest.contract_id == contract_id))),
                and_(AuditLog.target_entity == "document_archive_jobs", AuditLog.target_id.in_(
                    select(DocumentArchiveJob.id).where(DocumentArchiveJob.contract_id == contract_id))),
                and_(AuditLog.target_entity == "accounting_documents", AuditLog.target_id.in_(
                    select(AccountingDocument.id).where(AccountingDocument.contract_id == contract_id))))
            records = (await session.execute(select(AuditLog, User.full_name).select_from(AuditLog)
                .join(Contract, and_(Contract.id == contract_id, related))
                .join(Project).outerjoin(User, AuditLog.user_id == User.id)
                .where(Contract.id == contract_id, self._scope(actor),
                       ~AuditLog.action.startswith("workspace_"),
                       ~AuditLog.action.in_(("document_status", "view_document_request", "view_signed_review",
                           "review_creation_request", "request_revision_history", "document_notification", "document_notification_targets",
                           "accept_signed_document", "submit_signed_document", "start_signed_upload", "start_document_return", "archive_id_reserved")))
                .order_by(AuditLog.id.desc()).offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all()
            labels = {"create_draft": "Создание черновика", "download_draft": "Скачивание черновика",
                      "set_contract_registry_status": "Изменение статуса работы", "registry_update": "Обновление из реестра",
                      "registry_create": "Добавление из реестра", "populate_contract_finance": "Сохранение графика оплат", "invoice_confirmed": "Выставление счёта",
                      "invoice_file_received": "Выдача счёта", "closing_work_confirmed": "Подготовка акта/УПД по подтверждённому выполнению",
                      "closing_file_received": "Выдача акта/УПД"}
            labels.update(closing_signed_uploaded="Загрузка подписанного акта/УПД",
                closing_signature_confirmed="Подтверждение подписей акта/УПД",
                closing_signature_rejected="Отклонение подписанного акта/УПД",
                closing_signed_file_received="Выдача подписанного акта/УПД",
                contract_completed="Полное завершение договора")
            labels.update(request_submitted="Передача на согласование", approve_contract_request="Утверждение анкеты",
                return_document_request="Возврат анкеты", signed_document_submitted="Загрузка подписанного экземпляра",
                register_signed_document="Регистрация подписания", reject_signed_document="Возврат подписанного экземпляра",
                download_signed_file="Выдача подписанного файла", archive_started="Выгрузка на Google Диск",
                archive_finished="Результат выгрузки на Google Диск", grant_signed_file="Разрешение на выдачу файла",
                close_obsolete_signed_submission="Закрытие другого экземпляра")
            results = {"success": "выполнено", "denied": "отказано", "failed": "ошибка"}
            lines = [f"История · договор № {row[0].contract_number}"]
            for log, name in records[:self.PAGE_SIZE]:
                stamp = log.created_at.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
                lines.append(f"{stamp} · {name or 'Система'}\n{labels.get(log.action, 'Действие с договором')}: {results.get(log.result, 'зафиксировано')}")
            if not records:
                lines.append("Событий пока нет.")
            buttons = []
            self._pages(buttons, page, len(records) > self.PAGE_SIZE, f"history:{contract_id}")
            buttons.append(("К договору", f"contract:{contract_id}"))
            return Screen("\n\n".join(lines), tuple(buttons))

    async def statuses(self, telegram_id, contract_id, *, private, value=None):
        async with self._read(telegram_id, private, "workspace_status_options", "contracts", contract_id, owner=True) as (session, actor):
            if actor is None:
                return self._denied()
            row = await self._contract(session, actor, contract_id)
            if row is None:
                self._not_found(session, actor, telegram_id, "contracts", contract_id)
                return self._missing()
            contract, project, _ = row
            if value is None:
                return Screen(f"Выберите статус работы договора № {contract.contract_number}. Подпись и оплата не изменяются.",
                              tuple((label, f"status_confirm:{contract_id}:{key}") for key, label in REGISTRY_STATES.items())
                              + (("Отмена", f"contract:{contract_id}"),))
            if value not in REGISTRY_STATES:
                raise ValueError("Неизвестный статус")
            return Screen(f"Договор № {contract.contract_number}\nСтатус в реестре: {REGISTRY_STATES[value]}\n"
                          f"В сводке: {overview_status(project.work_status.value, value)}\nПодпись и оплата не изменяются.",
                          (("Подтвердить изменение", f"status_apply:{contract_id}:{value}"), ("Отмена", f"contract:{contract_id}")))

    async def staff(self, telegram_id, target_id, *, private, specialist=False, page=0, selected=None):
        self._page(page)
        async with self._read(telegram_id, private, "workspace_staff_options", target_id=target_id, owner=True) as (session, actor):
            if actor is None:
                return self._denied()
            if specialist:
                row = (await session.execute(select(ContractService, Project, ServiceOffering.name).select_from(ContractService)
                    .join(Contract).join(Project).join(ServiceOffering, ContractService.service_offering_id == ServiceOffering.id)
                    .where(ContractService.id == target_id).with_for_update(of=Project))).first()
                if row is None:
                    self._not_found(session, actor, telegram_id, "contract_services", target_id)
                    return self._missing()
                service, project, service_name = row
                back = f"contract:{service.contract_id}"
                context = f"\nУслуга: {service_name} · ID {service.id}"
                valid_staff = or_(User.role.in_((UserRole.OWNER, UserRole.PM)),
                                  and_(User.role == UserRole.SALES, User.id == project.assigned_sales_id))
                kind, label = "specialist", "исполнителя услуги"
            else:
                project = await session.get(Project, target_id, with_for_update=True)
                if project is None:
                    self._not_found(session, actor, telegram_id, "projects", target_id)
                    return self._missing()
                back, valid_staff = f"project:{target_id}:0", User.role == UserRole.SALES
                context = ""
                kind, label = "manager", "менеджера клиента"
            stmt = select(User).where(User.is_active, valid_staff)
            if selected is not None:
                if specialist and selected == 0:
                    return Screen(f"Снять исполнителя услуги?\nКлиент: {project.legal_entity_name}{context}",
                                  (("Подтвердить снятие", f"specialist_apply:{target_id}:none"), ("Отмена", back)))
                user = await session.scalar(stmt.where(User.telegram_id == selected))
                if user is None:
                    return Screen("Сотрудник больше недоступен для назначения.", (("Назад", back),))
                return Screen(f"Назначить {label}: {user.full_name}\nКлиент: {project.legal_entity_name}\nИНН: {project.inn}{context}",
                              (("Подтвердить назначение", f"{kind}_apply:{target_id}:{selected}"), ("Отмена", back)))
            users = list((await session.scalars(stmt.order_by(User.full_name, User.id)
                .offset(page * self.PAGE_SIZE).limit(self.PAGE_SIZE + 1))).all())
            buttons = [(user.full_name[:60], f"{kind}_confirm:{target_id}:{user.telegram_id}") for user in users[:self.PAGE_SIZE]]
            self._pages(buttons, page, len(users) > self.PAGE_SIZE, f"{'specialists' if specialist else 'managers'}:{target_id}")
            if specialist:
                buttons.append(("Снять исполнителя", f"specialist_clear:{target_id}"))
            buttons.append(("Отмена", back))
            text = f"Выберите {label} для {project.legal_entity_name}.{context}" if users else "Нет доступных сотрудников для назначения."
            return Screen(text, tuple(buttons))

    async def service_contract(self, telegram_id, service_id, *, private):
        async with self._read(telegram_id, private, "workspace_service", owner=True) as (session, actor):
            if actor is None:
                return None
            return await session.scalar(select(ContractService.contract_id).join(Contract).join(Project)
                .where(ContractService.id == service_id, self._scope(actor)))
