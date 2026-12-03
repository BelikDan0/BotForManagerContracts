from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.integrations.google_drive_auth import DRIVE_SCOPE, DriveAuthError, load_user_credentials, login, save_credentials
from src.integrations.google_drive_errors import classify_drive_error
from src.integrations.google_status import check_google_connections


class DriveOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'token.json'
        self.path.write_text('{}')
        self.credential = Mock(valid=True, refresh_token='synthetic-refresh')
        self.credential.has_scopes.return_value = True
        self.credential.to_json.return_value = '{"token":"synthetic-token"}'
        self.cls = Mock()
        self.cls.from_authorized_user_file.return_value = self.credential

    def test_missing_token_reports_setup_command(self):
        self.path.unlink()
        with self.assertRaises(DriveAuthError) as error:
            load_user_credentials(self.path, credential_class=self.cls)
        self.assertEqual(error.exception.code, 'oauth_token_missing')
        self.assertIn('python -m src.tools.google_drive_auth', str(error.exception))

    def test_valid_token_does_not_open_browser_or_refresh(self):
        self.assertIs(load_user_credentials(self.path, credential_class=self.cls), self.credential)
        self.credential.refresh.assert_not_called()
        self.credential.has_scopes.assert_called_once_with([DRIVE_SCOPE])

    def test_expired_token_refreshes_and_persists(self):
        self.credential.valid = False
        factory = Mock(return_value='synthetic-request')
        load_user_credentials(self.path, credential_class=self.cls, request_factory=factory)
        self.credential.refresh.assert_called_once_with('synthetic-request')
        self.assertEqual(self.path.read_text(), self.credential.to_json())

    def test_refresh_exception_is_redacted(self):
        self.credential.valid = False
        self.credential.refresh.side_effect = RuntimeError('SECRET_REFRESH_TOKEN')
        with self.assertRaises(DriveAuthError) as error:
            load_user_credentials(self.path, credential_class=self.cls, request_factory=Mock())
        self.assertEqual(error.exception.code, 'oauth_refresh_failed')
        self.assertNotIn('SECRET_REFRESH_TOKEN', str(error.exception))
        self.assertEqual(self.path.read_text(), '{}')

    def test_missing_scope_is_not_silently_granted(self):
        self.credential.has_scopes.return_value = False
        with self.assertRaises(DriveAuthError) as error:
            load_user_credentials(self.path, credential_class=self.cls)
        self.assertEqual(error.exception.code, 'oauth_scope_missing')

    def test_refresh_token_required_for_unattended_work(self):
        self.credential.refresh_token = None
        with self.assertRaises(DriveAuthError) as error:
            load_user_credentials(self.path, credential_class=self.cls)
        self.assertEqual(error.exception.code, 'oauth_refresh_missing')

    def test_corrupt_token_redacted(self):
        self.cls.from_authorized_user_file.side_effect = ValueError('SECRET_JSON')
        with self.assertRaises(DriveAuthError) as error:
            load_user_credentials(self.path, credential_class=self.cls)
        self.assertEqual(error.exception.code, 'oauth_token_invalid')
        self.assertNotIn('SECRET_JSON', str(error.exception))

    def test_login_uses_loopback_offline_consent(self):
        client = Path(self.temp.name) / 'client.json'
        client.write_text('{}')
        flow = Mock()
        flow.from_client_secrets_file.return_value.run_local_server.return_value = self.credential
        login(client, self.path, flow_class=flow)
        options = flow.from_client_secrets_file.return_value.run_local_server.call_args.kwargs
        self.assertEqual(options['host'], '127.0.0.1')
        self.assertEqual(options['access_type'], 'offline')
        self.assertEqual(options['prompt'], 'consent')
        self.assertEqual(self.path.read_text(), self.credential.to_json())

    def test_failed_save_leaves_original_intact(self):
        with patch('src.integrations.google_drive_auth.os.replace', side_effect=PermissionError('SECRET_PATH')):
            with self.assertRaises(DriveAuthError) as error:
                save_credentials(self.credential, self.path)
        self.assertEqual(error.exception.code, 'oauth_save_failed')
        self.assertEqual(self.path.read_text(), '{}')
        self.assertEqual(list(self.path.parent.glob('.drive-token-*')), [])

    def test_oauth_my_drive_diagnostics_do_not_require_shared_drive(self):
        settings = SimpleNamespace(google_drive_auth_mode='oauth', google_drive_oauth_token_path=self.path)
        with patch('src.integrations.google_status.GoogleDriveService') as drive, patch('src.integrations.google_status.GoogleSheetsService'):
            drive.return_value.check_connection.return_value = {'can_add_children': True, 'shared_drive': False}
            result = check_google_connections(settings)
        self.assertEqual(result[0].code, 'ok')
        self.assertIn('OAuth', result[0].message)

    def test_scope_warning_preserved_for_service_account(self):
        settings = SimpleNamespace(google_drive_auth_mode='service_account')
        with patch('src.integrations.google_status.GoogleDriveService') as drive, patch('src.integrations.google_status.GoogleSheetsService'):
            drive.return_value.check_connection.return_value = {'can_add_children': True, 'shared_drive': False}
            result = check_google_connections(settings)
        self.assertEqual(result[0].code, 'shared_drive_required')

    def test_error_classification_never_returns_raw_response(self):
        import json
        for reason, expected, retry in [('storageQuotaExceeded', 'drive_storage_quota', False),
                                       ('userRateLimitExceeded', 'drive_rate_limit', True),
                                       ('insufficientFilePermissions', 'drive_forbidden', False)]:
            error = RuntimeError('SECRET_URL')
            error.resp = SimpleNamespace(status=403)
            error.content = json.dumps({'error': {'message': 'SECRET', 'errors': [{'reason': reason}]}}).encode()
            self.assertEqual(classify_drive_error(error), (expected, retry))
