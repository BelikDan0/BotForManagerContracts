"""Shared registry labels; document signing never determines work activity."""

DOCUMENT_STATES = {"draft": "Черновик", "signed": "Подписан", "superseded": "Заменён"}
REGISTRY_STATES = {"active": "Активен", "paused": "На паузе", "archived": "Архив"}


def overview_status(project_status: str, registry_status: str) -> str:
    if project_status == "завершен" or registry_status == "archived":
        return "Архив"
    if project_status == "на паузе" or registry_status == "paused":
        return "На паузе"
    return "Активен"


def sync_notice(*, enabled: bool, mock: bool, overviews_enabled: bool = True) -> str:
    if not enabled:
        return "Автоматическая выгрузка выключена: Google Таблица не обновляется."
    if mock:
        return "Включена имитация выгрузки: Google Таблица не обновляется."
    text = "Обновление Google Таблицы выполняется фоном. Результат: /registry_status."
    if not overviews_enabled:
        text += " Обновление сводок «Клиенты»/«Архив» выключено; выгружаются основные вкладки."
    return text
