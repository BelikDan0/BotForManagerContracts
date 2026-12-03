"""Serialization and checkpoint rules independent of Telegram and the database."""
from copy import deepcopy
import json


def dialog_key(bot_id, chat_id, user_id, thread_id=None, business_connection_id=None, destiny="default"):
    return json.dumps([bot_id, chat_id, user_id, thread_id, business_connection_id, destiny], separators=(",", ":"))


def dialog_data(data):
    if not isinstance(data, dict):
        raise ValueError("Данные анкеты должны быть словарём")
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > 256 * 1024:
        raise ValueError("Анкета превышает допустимый размер")
    return json.loads(encoded)


def checkpoint(state, data, saved_state, saved_data):
    if state == "ContractWizard:complete":
        return None, {}
    if state and state.startswith("ContractWizard:") and data.get("request_id"):
        return state, deepcopy(data)
    return saved_state, deepcopy(saved_data)


class DialogStorageError(RuntimeError):
    """Safe persistence failure, distinct from document/PDF generation failures."""


def choice_pairs(rows):
    """Detach DB result rows into explicit JSON-safe choice DTOs.

    SQLAlchemy Row iterates like a tuple but isn't itself JSON serializable.
    Keep IDs numeric and display labels exact; never stringify arbitrary objects.
    """
    result = []
    for row in rows:
        key, label = row
        if isinstance(key, bool) or not isinstance(key, int) or key <= 0 or not isinstance(label, str):
            raise ValueError('Некорректные данные списка выбора')
        result.append((key, label))
    return result
