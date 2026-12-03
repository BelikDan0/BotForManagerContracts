"""Safe Drive diagnostics and strict eligibility for ID replacement."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from src.integrations.google_drive_errors import (
    DriveRequestError, can_replace_reservation, drive_request, safe_drive_details,
)
from src.integrations.google_drive import GoogleDriveService


def http_error(message, *, status=400, reason='invalid'):
    error = RuntimeError('SECRET_REQUEST_URL')
    error.resp = SimpleNamespace(status=status)
    error.content = json.dumps({'error': {'message': message, 'errors': [{'reason': reason}]}}).encode()
    return error


class DriveRequestErrorTests(unittest.TestCase):
    def test_invalid_id_detected_without_echoing_message(self):
        error = DriveRequestError('reserved_probe', http_error('Invalid file ID: SECRET_ID'))
        self.assertTrue(can_replace_reservation(error))
        self.assertNotIn('SECRET', str(error) + str(error.content))

    def test_file_id_not_usable_is_recognized_without_message(self):
        error = DriveRequestError('file_upload', http_error('', reason='fileIdNotUsable'))
        self.assertEqual(error.google_reason, 'fileIdNotUsable')
        self.assertTrue(can_replace_reservation(error))

    def test_provided_id_not_usable_message_is_recognized(self):
        error = DriveRequestError('file_upload', http_error('The provided file ID is not usable. SECRET'))
        self.assertEqual(error.detail, 'invalid_file_id')
        self.assertTrue(can_replace_reservation(error))
        self.assertNotIn('SECRET', str(error))

    def test_already_used_id_is_not_replaced(self):
        error = DriveRequestError('file_upload', http_error('File ID in use', status=409, reason='fileIdInUse'))
        self.assertFalse(can_replace_reservation(error))

    def test_generic_400_never_replaces_id(self):
        error = DriveRequestError('file_upload', http_error('Bad request SECRET'))
        self.assertFalse(can_replace_reservation(error))

    def test_invalid_field_does_not_replace_id(self):
        error = DriveRequestError('file_upload', http_error('Invalid field selection SECRET'))
        self.assertEqual(error.detail, 'invalid_fields')
        self.assertFalse(can_replace_reservation(error))

    def test_query_error_does_not_replace_id(self):
        error = DriveRequestError('document_lookup', http_error('Invalid query: SECRET'))
        self.assertFalse(can_replace_reservation(error))
        self.assertEqual(error.detail, 'invalid_query')

    def test_invalid_id_on_other_stage_never_replaces_reservation(self):
        error = DriveRequestError('folder_create', http_error('Invalid ID: SECRET'))
        self.assertFalse(can_replace_reservation(error))

    def test_missing_file_permission_and_network_failure_do_not_replace_id(self):
        for status in [403, 404, 409, 500]:
            self.assertFalse(can_replace_reservation(DriveRequestError('reserved_probe', http_error('Invalid ID', status=status))))
        self.assertFalse(can_replace_reservation(TimeoutError()))

    def test_unknown_reason_is_redacted(self):
        error = http_error('SECRET', reason='SECRET_REASON')
        self.assertEqual(safe_drive_details(error)['google_reason'], 'other')

    def test_request_keeps_safe_stage(self):
        operation = Mock(side_effect=http_error('Invalid ID: SECRET'))
        with self.assertRaises(DriveRequestError) as caught:
            drive_request('reserved_probe', operation)
        self.assertEqual(caught.exception.stage, 'reserved_probe')
        self.assertNotIn('SECRET', str(caught.exception))

    def test_adapter_marks_failure_on_reserved_probe(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        client = Mock()
        client.files.return_value.get.return_value.execute.side_effect = http_error('Invalid file ID: SECRET')
        service = GoogleDriveService(SimpleNamespace(google_drive_folder_id='synthetic-root'), client=client)
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'signed.pdf'
            path.write_bytes(b'synthetic')
            with self.assertRaises(DriveRequestError) as caught:
                service.archive_document_once(path, key='signed:1', direction='Synthetic', brand='Synthetic',
                    legal_entity='Synthetic', contract='SYN-1', reserved_id='synthetic-old-id')
        self.assertTrue(can_replace_reservation(caught.exception))
        client.files.return_value.create.assert_not_called()
