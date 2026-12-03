"""User OAuth credentials for My Drive; no interactive login in the bot."""
from pathlib import Path
import os
import tempfile

DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive'


class DriveAuthError(ValueError):
    MESSAGES = {
        'oauth_token_missing': 'Не выполнен вход в Google Drive. Остановите бот и запустите python -m src.tools.google_drive_auth.',
        'oauth_token_invalid': 'Файл OAuth-токена Drive повреждён или имеет неверный формат. Повторите вход с --reauthorize.',
        'oauth_scope_missing': 'OAuth-токен не даёт нужный доступ к Google Drive. Повторите вход с --reauthorize.',
        'oauth_refresh_missing': 'Нет refresh token для фоновой работы. Повторите вход с --reauthorize.',
        'oauth_refresh_failed': 'Не удалось обновить OAuth-токен Drive: проверьте интернет и доступ приложения; при отзыве доступа повторите вход с --reauthorize.',
        'oauth_save_failed': 'Не удалось сохранить OAuth-токен Drive. Проверьте права записи в папку secrets.',
        'oauth_client_missing': 'Не найден JSON OAuth-клиента Desktop app. Сохраните его в GOOGLE_DRIVE_OAUTH_CLIENT_FILE.',
        'oauth_login_failed': 'Вход в Google не завершён. Проверьте OAuth-клиент Desktop app, тестового пользователя и разрешения приложения.',
    }

    def __init__(self, code):
        self.code = code
        super().__init__(self.MESSAGES[code])


def save_credentials(credentials, path: Path):
    """Atomic replacement prevents readers from seeing partial token JSON."""
    path = Path(path)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.drive-token-', suffix='.tmp', dir=path.parent)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(credentials.to_json())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        raise DriveAuthError('oauth_save_failed') from None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def load_user_credentials(path: Path, *, credential_class=None, request_factory=None):
    path = Path(path)
    if not path.is_file():
        raise DriveAuthError('oauth_token_missing')
    if credential_class is None:
        from google.oauth2.credentials import Credentials
        credential_class = Credentials
    try:
        # Preserve the granted scopes recorded by OAuth; don't silently add scopes.
        credentials = credential_class.from_authorized_user_file(str(path))
    except Exception:
        raise DriveAuthError('oauth_token_invalid') from None
    if not credentials.has_scopes([DRIVE_SCOPE]):
        raise DriveAuthError('oauth_scope_missing')
    if not credentials.refresh_token:
        raise DriveAuthError('oauth_refresh_missing')
    if not credentials.valid:
        if request_factory is None:
            from google.auth.transport.requests import Request
            request_factory = Request
        try:
            credentials.refresh(request_factory())
        except Exception:
            raise DriveAuthError('oauth_refresh_failed') from None
        save_credentials(credentials, path)
    return credentials


def login(client_path: Path, token_path: Path, *, flow_class=None):
    if not Path(client_path).is_file():
        raise DriveAuthError('oauth_client_missing')
    if flow_class is None:
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow_class = InstalledAppFlow
    try:
        flow = flow_class.from_client_secrets_file(str(client_path), scopes=[DRIVE_SCOPE])
        credentials = flow.run_local_server(
            host='127.0.0.1', port=0, open_browser=True, timeout_seconds=300,
            access_type='offline', prompt='consent',
            success_message='Google Drive connected. You can close this tab and return to the terminal.',
        )
        if not credentials.has_scopes([DRIVE_SCOPE]):
            raise DriveAuthError('oauth_scope_missing')
        if not credentials.refresh_token:
            raise DriveAuthError('oauth_refresh_missing')
    except DriveAuthError:
        raise
    except Exception:
        raise DriveAuthError('oauth_login_failed') from None
    save_credentials(credentials, token_path)
    return credentials
