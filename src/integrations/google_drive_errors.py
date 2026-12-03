"""Safe error categories: never log raw Google responses or request URLs."""
import json


def classify_drive_error(error):
    status = getattr(getattr(error, 'resp', None), 'status', None)
    reasons = set()
    try:
        payload = json.loads(error.content)
        reasons = {item.get('reason') for item in payload.get('error', {}).get('errors', []) if isinstance(item, dict)}
    except (ValueError, TypeError, AttributeError):
        pass
    if status == 403 and 'storageQuotaExceeded' in reasons:
        return 'drive_storage_quota', False
    if status == 403 and reasons & {'rateLimitExceeded', 'userRateLimitExceeded', 'quotaExceeded'}:
        return 'drive_rate_limit', True
    if status == 403 and reasons & {'accessNotConfigured', 'serviceDisabled'}:
        return 'drive_api_disabled', False
    if status == 403:
        return 'drive_forbidden', False
    if status == 401:
        return 'drive_auth_required', False
    code = f'drive_http_{status}' if isinstance(status, int) else 'document_archive_error'
    retry = status in {408, 409, 429} or (isinstance(status, int) and status >= 500)
    if status is None and not isinstance(error, ValueError):
        retry = True
    return code, retry


def drive_error_hint(code):
    return {
        'drive_400_reserved_probe': 'Google отклонил проверку сохранённого ID файла. Нужны stage/reason/detail из журнала; не сбрасывайте очередь вручную.',
        'drive_400_file_upload': 'Google отклонил запрос загрузки. Скопируйте строку stage/reason/detail из журнала.',
        'drive_400_document_lookup': 'Google отклонил запрос поиска ранее выгруженного документа. Нужны stage/reason/detail из журнала.',
        'drive_storage_quota': 'Google отклонил создание файла по квоте. Для личного Диска включите OAuth; сервисный аккаунт используйте с Shared Drive.',
        'drive_forbidden': 'Google запретил операцию. Проверьте права на папку и вложенные папки, выбранный аккаунт и Drive API.',
        'drive_auth_required': 'Google требует повторную авторизацию. Для OAuth выполните вход с --reauthorize.',
        'drive_api_disabled': 'Включите Google Drive API в проекте Google Cloud.',
        'drive_rate_limit': 'Google ограничил частоту запросов; очередь повторит попытку.',
    }.get(code, '')


SAFE_REASONS = frozenset({
    'invalid', 'badRequest', 'invalidArgument', 'invalidFileId', 'fileIdNotUsable',
    'fileIdInUse', 'invalidContent', 'invalidSharingRequest', 'invalidParent', 'notFound',
    'required', 'forbidden', 'insufficientPermissions', 'insufficientFilePermissions',
    'storageQuotaExceeded', 'rateLimitExceeded', 'userRateLimitExceeded',
    'quotaExceeded', 'accessNotConfigured', 'serviceDisabled', 'authError',
})


def safe_drive_details(error):
    """Return fixed categories, never arbitrary message/URLs from Google."""
    status = getattr(getattr(error, 'resp', None), 'status', None)
    reason, detail = 'unknown', 'unknown'
    try:
        payload = json.loads(error.content).get('error', {})
        entries = payload.get('errors') or []
        reasons = [e.get('reason') for e in entries if isinstance(e, dict)]
        reason = next((r for r in reasons if isinstance(r, str) and r in SAFE_REASONS), 'other' if reasons else 'unknown')
        # Inspect text only to assign a known category; do not return it.
        message = payload.get('message', '')
        normalized = message.casefold() if isinstance(message, str) else ''
        if any(phrase in normalized for phrase in ('invalid id', 'invalid file id', 'provided id is invalid', 'id is invalid', 'invalid value for: id',
                                                 'file id is not usable', 'file id is not valid')):
            detail = 'invalid_file_id'
        elif 'invalid field selection' in normalized:
            detail = 'invalid_fields'
        elif 'invalid query' in normalized:
            detail = 'invalid_query'
        elif 'invalid parent' in normalized:
            detail = 'invalid_parent'
    except (ValueError, TypeError, AttributeError):
        pass
    return {'http_status': status if isinstance(status, int) else None,
            'google_reason': reason, 'detail': detail}


class DriveRequestError(Exception):
    """A safe replacement for raw HttpError crossing the adapter boundary."""
    def __init__(self, stage, error):
        from types import SimpleNamespace
        info = safe_drive_details(error)
        self.stage, self.google_reason, self.detail = stage, info['google_reason'], info['detail']
        self.resp = SimpleNamespace(status=info['http_status'])
        self.content = json.dumps({'error': {'errors': [{'reason': self.google_reason}]}}).encode()
        super().__init__(f'Drive request failed: stage={stage};reason={self.google_reason};detail={self.detail}')


def drive_request(stage, operation):
    try:
        return operation()
    except Exception as error:
        if isinstance(getattr(getattr(error, 'resp', None), 'status', None), int):
            raise DriveRequestError(stage, error) from None
        raise


def can_replace_reservation(error):
    """Only an explicit invalid-ID rejection, never an arbitrary HTTP 400."""
    return (isinstance(error, DriveRequestError) and error.resp.status == 400
            and error.stage in {'reserved_probe', 'file_upload'}
            and (error.detail == 'invalid_file_id' or error.google_reason in {'invalidFileId', 'fileIdNotUsable'}))
