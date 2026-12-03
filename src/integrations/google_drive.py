"""Synchronous Drive adapter. Call via asyncio.to_thread from async handlers.

The caller is responsible for access checks and persisting returned IDs/audit.
Service accounts use Shared Drives; user OAuth supports My Drive.
"""
from __future__ import annotations

from src.integrations.google_drive_errors import drive_request

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.config import AppSettings

FOLDER_MIME = "application/vnd.google-apps.folder"
MIME_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GoogleDriveService:
    def __init__(self, settings: AppSettings, *, client: Any = None):
        self.settings = settings
        self._client = client
        if not settings.google_drive_folder_id.strip():
            raise ValueError("Задайте GOOGLE_DRIVE_FOLDER_ID")

    def authorize(self) -> Any:
        if self._client is None:
            from googleapiclient.discovery import build
            from google_auth_httplib2 import AuthorizedHttp
            import httplib2

            mode = getattr(self.settings, "google_drive_auth_mode", "service_account")
            if mode == "oauth":
                from src.integrations.google_drive_auth import load_user_credentials
                credentials = load_user_credentials(self.settings.google_drive_oauth_token_path)
            elif mode == "service_account":
                from google.oauth2.service_account import Credentials
                credentials = Credentials.from_service_account_file(
                    str(self.settings.google_credentials_path),
                    scopes=["https://www.googleapis.com/auth/drive"],
                )
            else:
                raise ValueError("Неизвестный способ авторизации Google Drive")
            self._client = build(
                "drive", "v3", http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=20)),
                cache_discovery=False,
            )
        return self._client

    def _ensure_folder(self, parent_id: str, name: str) -> str:
        files = self.authorize().files()
        result = drive_request("folder_lookup", lambda: files.list(
            q=(f"'{_escape(parent_id)}' in parents and name = '{_escape(name)}' "
               f"and mimeType = '{FOLDER_MIME}' and trashed = false"),
            fields="files(id)", pageSize=2,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute())
        matches = result.get("files", [])
        if len(matches) > 1:
            raise ValueError("Найдено несколько одноимённых папок; укажите правильную структуру в Drive")
        if matches:
            return matches[0]["id"]
        return drive_request("folder_create", lambda: files.create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id", supportsAllDrives=True,
        ).execute())["id"]

    def check_connection(self) -> dict[str, Any]:
        """Check root folder and creation capability without changing Drive."""
        root = self.authorize().files().get(
            fileId=self.settings.google_drive_folder_id,
            fields="id,mimeType,trashed,driveId,capabilities(canAddChildren)",
            supportsAllDrives=True,
        ).execute()
        if root.get("trashed") or root.get("mimeType") != FOLDER_MIME:
            raise ValueError("Корневая папка недоступна или удалена")
        return {
            "can_add_children": root.get("capabilities", {}).get("canAddChildren", False),
            "shared_drive": bool(root.get("driveId")),
        }

    def ensure_contract_folder(
        self, *, direction: str, brand: str, legal_entity: str, contract: str,
    ) -> str:
        """Return/create root / direction / brand / legal entity / contract."""
        names = [direction, brand, legal_entity, contract]
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise ValueError("Все четыре уровня папок должны быть заполнены")
        root = drive_request("root_lookup", lambda: self.authorize().files().get(
            fileId=self.settings.google_drive_folder_id,
            fields="id,mimeType,trashed", supportsAllDrives=True,
        ).execute())
        if root.get("trashed") or root.get("mimeType") != FOLDER_MIME:
            raise ValueError("GOOGLE_DRIVE_FOLDER_ID должен указывать на действующую папку")
        parent = root["id"]
        for name in names:
            parent = self._ensure_folder(parent, name.strip())
        return parent

    def upload_file(self, path: str | Path, *, folder_id: str) -> dict[str, Any]:
        """Create a new file/version; return id, name and webViewLink."""
        from googleapiclient.http import MediaFileUpload

        path = Path(path)
        if path.suffix.lower() not in MIME_TYPES:
            raise ValueError("Допустимы только .docx и .pdf")
        if not path.is_file():
            raise FileNotFoundError("Файл договора не найден")
        media = MediaFileUpload(str(path), mimetype=MIME_TYPES[path.suffix.lower()], resumable=True)
        return self.authorize().files().create(
            body={"name": path.name, "parents": [folder_id]}, media_body=media,
            fields="id,name,webViewLink", supportsAllDrives=True,
        ).execute()

    def upload_contract(
        self, *, direction: str, brand: str, legal_entity: str, contract: str,
        docx_path: str | Path, pdf_path: str | Path,
    ) -> dict[str, Any]:
        """Upload both formats; do not automatically retry this non-idempotent call."""
        for path, suffix in ((docx_path, ".docx"), (pdf_path, ".pdf")):
            if Path(path).suffix.lower() != suffix or not Path(path).is_file():
                raise ValueError(f"Не найден файл договора формата {suffix}")
        folder_id = self.ensure_contract_folder(
            direction=direction, brand=brand, legal_entity=legal_entity, contract=contract,
        )
        return {
            "folder_id": folder_id,
            "docx": self.upload_file(docx_path, folder_id=folder_id),
            "pdf": self.upload_file(pdf_path, folder_id=folder_id),
        }

    def reserve_file_id(self):
        ids = drive_request("reserve_id", lambda: self.authorize().files().generateIds(count=1, space="drive").execute()).get("ids", [])
        if len(ids) != 1 or not isinstance(ids[0], str) or not ids[0]:
            raise ValueError("Drive не выдал ID для документа")
        return ids[0]

    def archive_document_once(self, path, *, key, direction, brand, legal_entity, contract, signed=False, reserved_id=None, document_folder=None):
        """Find by a stable outbox key before creating: safe after a lost reply."""
        from hashlib import md5, sha256

        path = Path(path)
        if path.suffix.lower() not in MIME_TYPES or not path.is_file():
            raise ValueError("Файл документа недоступен")
        files = self.authorize().files()
        remote_key = sha256((self.settings.google_drive_folder_id + ":" + key).encode()).hexdigest()
        def validate(item):
            with path.open("rb") as stream:
                digest = md5(usedforsecurity=False)
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            if item.get("md5Checksum") != digest.hexdigest() or int(item.get("size", -1)) != path.stat().st_size:
                raise ValueError("Сохранённый на Диске файл отличается от исходного")
            return item["id"]
        if reserved_id:
            try:
                item = drive_request("reserved_probe", lambda: files.get(fileId=reserved_id, fields="id,size,md5Checksum,appProperties,trashed", supportsAllDrives=True).execute())
            except Exception as error:
                if getattr(getattr(error, "resp", None), "status", None) != 404:
                    raise
            else:
                if item.get("trashed"):
                    raise ValueError("Документ на Диске находится в корзине; восстановите его перед повтором")
                if item.get("appProperties", {}).get("document_job_key") != remote_key:
                    raise ValueError("ID документа связан с другим заданием")
                return validate(item)
        found = drive_request("document_lookup", lambda: files.list(q=("trashed = false and "
            f"appProperties has {{ key='document_job_key' and value='{remote_key}' }}"),
            fields="files(id,size,md5Checksum)", pageSize=2, supportsAllDrives=True, includeItemsFromAllDrives=True).execute()).get("files", [])
        if len(found) > 1:
            raise ValueError("Повторные файлы с одним ключом: требуется сверка")
        if found:
            return validate(found[0])
        if not reserved_id:
            raise ValueError("Перед загрузкой требуется сохранить зарезервированный ID в очереди")
        parent = self.ensure_contract_folder(direction=direction, brand=brand, legal_entity=legal_entity, contract=contract)
        folder_name = document_folder or ("Подписанные" if signed else "Черновики")
        if folder_name not in {"Подписанные", "Черновики", "Счета", "Закрывающие документы"}:
            raise ValueError("Неизвестная папка документов")
        folder = self._ensure_folder(parent, folder_name)
        from googleapiclient.http import MediaFileUpload
        result = drive_request("file_upload", lambda: files.create(body={"id": reserved_id, "name": f"{key.replace(':', '-')}{path.suffix.lower()}", "parents": [folder],
            "appProperties": {"document_job_key": remote_key}},
            media_body=MediaFileUpload(str(path), mimetype=MIME_TYPES[path.suffix.lower()], resumable=True),
            fields="id", supportsAllDrives=True).execute())
        return result["id"]
