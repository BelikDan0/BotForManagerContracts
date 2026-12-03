"""Optional PostgreSQL checks of reservation persistence; no Google requests."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

URL = os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import select
    from tests import test_sheets_sync_postgres as fixtures
    from src.models import AuditLog, DocumentArchiveJob
    from src.integrations.document_workflow import file_hash
    from src.integrations.google_drive_errors import DriveRequestError
    from src.services.document_archive import DocumentArchiveWorker
    from tests.test_drive_request_errors import http_error


@unittest.skipUnless(URL, 'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class ArchiveRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        path = self.root / 'synthetic.pdf'
        path.write_bytes(b'synthetic-pdf')
        async with self.sessions.begin() as session:
            row = DocumentArchiveJob(job_key='draft:synthetic', kind='draft_pdf', contract_id=self.contract_id,
                file_path=str(path), file_sha256=file_hash(path), status='pending', attempts=0,
                reserved_file_id='synthetic-old-id')
            session.add(row)
            await session.flush()
            self.job_id = row.id
        self.drive = Mock()
        settings = SimpleNamespace(google_drive_sync_enabled=True, google_drive_folder_id='synthetic-root')
        self.worker = DocumentArchiveWorker(self.sessions, self.engine, settings, self.root, drive=self.drive)

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def test_invalid_old_id_replaced_then_synced(self):
        self.drive.reserve_file_id.return_value = 'synthetic-new-id'
        self.drive.archive_document_once.side_effect = [DriveRequestError('reserved_probe', http_error('Invalid file ID')), 'synthetic-uploaded']
        await self.worker.run_once()
        async with self.sessions() as session:
            row = await session.get(DocumentArchiveJob, self.job_id)
            self.assertEqual(row.status, 'synced')
            self.assertEqual(row.reserved_file_id, 'synthetic-new-id')
            self.assertEqual(row.drive_file_id, 'synthetic-uploaded')
            self.assertIsNotNone(await session.scalar(select(AuditLog).where(AuditLog.action == 'archive_invalid_reservation_replaced')))
        self.assertEqual(self.drive.archive_document_once.call_args_list[1].kwargs['reserved_id'], 'synthetic-new-id')

    async def test_unknown_400_retains_id_and_reports_stage(self):
        self.drive.archive_document_once.side_effect = DriveRequestError('file_upload', http_error('Bad request'))
        await self.worker.run_once()
        self.drive.reserve_file_id.assert_not_called()
        async with self.sessions() as session:
            row = await session.get(DocumentArchiveJob, self.job_id)
            self.assertEqual(row.status, 'failed')
            self.assertEqual(row.error_code, 'drive_400_file_upload')
            self.assertEqual(row.reserved_file_id, 'synthetic-old-id')

    async def test_lost_reply_keeps_id_for_safe_retry(self):
        self.drive.archive_document_once.side_effect = TimeoutError('Synthetic lost reply')
        await self.worker.run_once()
        self.drive.reserve_file_id.assert_not_called()
        async with self.sessions() as session:
            row = await session.get(DocumentArchiveJob, self.job_id)
            self.assertEqual(row.status, 'retry')
            self.assertEqual(row.reserved_file_id, 'synthetic-old-id')
