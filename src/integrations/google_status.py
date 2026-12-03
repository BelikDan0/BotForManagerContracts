"""Read-only diagnostics with messages safe for chat, audit and logs."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from src.integrations.google_drive_auth import DriveAuthError
from src.integrations.google_drive import GoogleDriveService
from src.integrations.google_sheets import GoogleSheetsService, SheetsHeaderError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    service: str
    code: str
    message: str


def _check(service: str, operation: Callable[[], CheckResult], *, credentials_path=None) -> CheckResult:
    try:
        result = operation()
    except DriveAuthError as error:
        result = CheckResult(service, error.code, "❌ " + str(error))
    except FileNotFoundError:
        message = "❌ Файл ключа не найден. Проверьте GOOGLE_APPLICATION_CREDENTIALS."
        if credentials_path is not None:
            message += "\nИщу файл: " + str(credentials_path)
        message += ("\nОтносительный путь считается от корня проекта, где лежит .env. "
                    "После изменения .env перезапустите бота.")
        result = CheckResult(service, "credentials_missing", message)
    except ImportError:
        result = CheckResult(service, "dependency_missing", "❌ Не установлены библиотеки. Выполните pip install -r requirements.txt.")
    except SheetsHeaderError as error:
        result = CheckResult(service, "invalid_headers", "❌ " + str(error))
    except Exception as error:
        # Never expose exception text/traceback: Google errors can include IDs,
        # request URLs, credential contents and confidential response payloads.
        status = getattr(getattr(error, "resp", None), "status", None)
        if status is None:
            status = getattr(getattr(error, "response", None), "status_code", None)
        cause = getattr(error, "__cause__", None)
        if status is None and cause is not None:
            status = getattr(getattr(cause, "response", None), "status_code", None)
        logger.info("Google integration failure service=%s exception=%s http_status=%s",
                    service, type(error).__name__, status)
        if status == 403 or isinstance(error, PermissionError):
            code, message = "forbidden", "❌ Нет доступа: проверьте права сервисного аккаунта и включение API в Google Cloud."
        elif status == 404 or type(error).__name__ in {"SpreadsheetNotFound", "WorksheetNotFound"}:
            code, message = "not_found", "❌ Папка, таблица или лист не найдены. Проверьте ID и права доступа."
        elif isinstance(error, ValueError):
            code, message = "invalid_configuration", "❌ Проверьте ID, JSON-ключ и структуру: папка Drive; заголовки Sheets на строке 4."
        else:
            code, message = "connection_failed", "❌ Не удалось подключиться. Проверьте интернет, ключ, API и настройки Google."
        result = CheckResult(service, code, message)
    logger.info("Google integration check service=%s result=%s", result.service, result.code)
    return result


def check_google_connections(settings) -> list[CheckResult]:
    """Run independently, so a failed Drive check does not hide Sheets status."""
    def drive():
        info = GoogleDriveService(settings).check_connection()
        if not info["can_add_children"]:
            return CheckResult("Drive", "read_only", "⚠️ Папка доступна, но нет права создавать файлы и папки.")
        if getattr(settings, "google_drive_auth_mode", "service_account") == "oauth":
            return CheckResult("Drive", "ok", "✅ Drive подключён через ваш Google-аккаунт (OAuth). Папка доступна, право создания файлов есть. Загрузка файла не проверялась.")
        if not info["shared_drive"]:
            return CheckResult("Drive", "shared_drive_required", "⚠️ Папка доступна, но находится вне Shared Drive. Загрузка сервисным аккаунтом может завершиться ошибкой квоты.")
        return CheckResult("Drive", "ok", "✅ Папка доступна на Shared Drive, право создания файлов есть.")

    def sheets():
        GoogleSheetsService(settings).check_connection()
        return CheckResult("Sheets", "ok", "✅ Таблица доступна, все обязательные заголовки найдены на строке 4.")

    credentials_path = getattr(settings, "google_credentials_path", None)
    drive_path = getattr(settings, "google_drive_oauth_token_path", None) if getattr(settings, "google_drive_auth_mode", "service_account") == "oauth" else credentials_path
    return [_check("Drive", drive, credentials_path=drive_path),
            _check("Sheets", sheets, credentials_path=credentials_path)]
