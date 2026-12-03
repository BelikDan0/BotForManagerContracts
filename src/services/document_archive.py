"""Durable Drive outbox; local registration and remote archival have distinct states."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import or_, select, text

from src.integrations.document_workflow import checked_path, file_hash
from src.integrations.google_drive import GoogleDriveService
from src.integrations.google_drive_errors import classify_drive_error, safe_drive_details, can_replace_reservation
from src.models import AccountingDocument, Brand, Contract, DocumentArchiveJob, Project
from src.services.audit import add_audit

logger = logging.getLogger(__name__)


class DocumentArchiveWorker:
    def __init__(self, sessions, engine, settings, root, *, drive=None):
        self.sessions, self.engine, self.settings, self.root = sessions, engine, settings, root
        self.drive = drive

    async def run_once(self):
        if not self.settings.google_drive_sync_enabled or not self.settings.google_drive_folder_id:
            return False
        async with self.engine.begin() as connection:
            if not await connection.scalar(text("SELECT pg_try_advisory_xact_lock(752052, 2)")):
                return False
            async with self.sessions.begin() as session:
                now = datetime.now(timezone.utc)
                row = await session.scalar(select(DocumentArchiveJob).where(
                    DocumentArchiveJob.status.in_(("pending", "retry", "running")),
                    or_(DocumentArchiveJob.next_attempt_at.is_(None), DocumentArchiveJob.next_attempt_at <= now),
                ).order_by(DocumentArchiveJob.id).limit(1).with_for_update())
                if row is None:
                    return False
                contract, project, brand = (await session.execute(select(Contract, Project, Brand).select_from(Contract)
                    .join(Project).join(Brand).where(Contract.id == row.contract_id))).one()
                row.status, row.attempts, row.next_attempt_at = "running", row.attempts + 1, None
                job_id, attempt, path, checksum = row.id, row.attempts, row.file_path, row.file_sha256
                reserved_id = row.reserved_file_id
                metadata = dict(key=row.job_key, direction=(contract.terms_json or {}).get("direction", "Не указано"),
                    brand=brand.name, legal_entity=project.legal_entity_name, contract=f"{contract.contract_number} · ID {contract.id}",
                    signed=row.kind == "signed")
                if row.kind in {"addendum_docx", "addendum_pdf", "addendum_signed"}:
                    metadata["document_folder"] = "Допсоглашения"
                elif row.kind in {"invoice_docx", "invoice_pdf"}:
                    metadata["document_folder"] = "Счета"
                elif row.kind in {"closing_docx", "closing_pdf", "closing_signed"}:
                    metadata["document_folder"] = "Закрывающие документы"
                add_audit(session, actor=None, actor_telegram_id=None, target_entity="document_archive_jobs", target_id=job_id,
                          action="archive_started", reason=f"attempt={attempt}", result="running")
            failure, retryable, file_id = None, False, None
            try:
                local = checked_path(self.root, path)
                if await asyncio.to_thread(file_hash, local) != checksum:
                    raise ValueError("Local checksum mismatch")
                if self.drive is None:
                    self.drive = GoogleDriveService(self.settings)
                if not reserved_id:
                    reserved_id = await asyncio.to_thread(self.drive.reserve_file_id)
                    if not isinstance(reserved_id, str) or not reserved_id:
                        raise ValueError("Drive did not reserve a file ID")
                    async with self.sessions.begin() as session:
                        reservation = await session.get(DocumentArchiveJob, job_id, with_for_update=True)
                        reservation.reserved_file_id = reserved_id
                        add_audit(session, actor=None, actor_telegram_id=None, target_entity="document_archive_jobs", target_id=job_id,
                                  action="archive_id_reserved", reason="persisted_before_upload", result="success")
                metadata["reserved_id"] = reserved_id
                for replacement in range(2):
                    try:
                        file_id = await asyncio.to_thread(self.drive.archive_document_once, local, **metadata)
                        break
                    except Exception as error:
                        if replacement or not can_replace_reservation(error):
                            raise
                        # Google explicitly rejected the ID, not the document.
                        # Never change the reservation after an ambiguous network failure.
                        fresh_id = await asyncio.to_thread(self.drive.reserve_file_id)
                        if not isinstance(fresh_id, str) or not fresh_id or fresh_id == metadata["reserved_id"]:
                            raise ValueError("Drive did not return a new reservation") from None
                        async with self.sessions.begin() as session:
                            reservation = await session.get(DocumentArchiveJob, job_id, with_for_update=True)
                            reservation.reserved_file_id = fresh_id
                            add_audit(session, actor=None, actor_telegram_id=None,
                                      target_entity="document_archive_jobs", target_id=job_id,
                                      action="archive_invalid_reservation_replaced",
                                      reason="explicit_invalid_file_id;persisted_before_upload", result="success")
                        metadata["reserved_id"] = fresh_id
                        logger.info("Document archive job=%s replaced rejected reservation", job_id)
                if not isinstance(file_id, str) or not file_id:
                    raise ValueError("Drive did not return a file ID")
            except Exception as error:
                failure, retryable = classify_drive_error(error)
                info = safe_drive_details(error)
                stage = getattr(error, "stage", "archive")
                detail = getattr(error, "detail", info["detail"])
                if failure == "drive_http_400":
                    failure = "drive_400_" + stage
                logger.error("Document archive job=%s error=%s code=%s stage=%s reason=%s detail=%s",
                             job_id, type(error).__name__, failure, stage, info["google_reason"], detail)
            async with self.sessions.begin() as session:
                row = await session.get(DocumentArchiveJob, job_id, with_for_update=True)
                if row.status != "running" or row.attempts != attempt:
                    return True
                row.error_code = failure
                if failure is None:
                    row.status, row.drive_file_id, row.next_attempt_at = "synced", file_id, None
                    if row.kind == "signed":
                        contract = await session.get(Contract, row.contract_id, with_for_update=True)
                        if row.job_key == f"signed:{contract.signed_submission_id}":
                            contract.drive_file_id = file_id
                    if row.kind in {"invoice_pdf", "closing_pdf"}:
                        parts = row.job_key.split(":")
                        if len(parts) == 3 and parts[0] == ("invoice" if row.kind == "invoice_pdf" else "closing") and parts[1].isdigit():
                            invoice = await session.get(AccountingDocument, int(parts[1]), with_for_update=True)
                            if invoice and invoice.contract_id == row.contract_id and invoice.file_path == row.file_path:
                                invoice.drive_file_id = file_id
                else:
                    retry = retryable and attempt < 8
                    row.status = "retry" if retry else "failed"
                    row.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 5 * 2 ** (attempt - 1))) if retry else None
                add_audit(session, actor=None, actor_telegram_id=None, target_entity="document_archive_jobs", target_id=job_id,
                          action="archive_finished", reason=f"attempt={attempt};code={failure or 'ok'}", result="failed" if failure else "success")
            return True

    async def run(self, stop):
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except Exception as error:
                logger.error("Document archive worker error=%s", type(error).__name__)
                worked = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.2 if worked else 5)
            except TimeoutError:
                pass
