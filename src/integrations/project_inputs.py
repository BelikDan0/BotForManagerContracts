"""Strict command input parsing; no generated status transitions or assignments."""
WORK_ALIASES = {
    "актив": "в работе", "активен": "в работе", "активный": "в работе",
    "active": "в работе", "в работе": "в работе", "paused": "на паузе", "на паузе": "на паузе",
    "completed": "завершен", "завершен": "завершен", "завершён": "завершен",
}
REGISTRY_ALIASES = {
    "актив": "active", "активный": "active",
    "active": "active", "активен": "active", "paused": "paused", "на паузе": "paused",
    "archived": "archived", "архив": "archived",
}


def positive_id(value: str, *, telegram: bool = False) -> int:
    """Reject signs, booleans, SQL fragments and numbers outside DB column bounds."""
    if not value.isascii() or not value.isdigit() or len(value) > (19 if telegram else 10):
        raise ValueError("Укажите положительный числовой ID")
    number = int(value)
    if not 0 < number < 2 ** (63 if telegram else 31):
        raise ValueError("ID вне допустимого диапазона")
    return number


def work_status(value: str) -> str:
    try:
        return WORK_ALIASES[" ".join(value.casefold().replace("_", " ").split())]
    except KeyError:
        raise ValueError("Статус: active, paused или completed") from None


def registry_status(value: str) -> str:
    try:
        return REGISTRY_ALIASES[" ".join(value.casefold().replace("_", " ").split())]
    except KeyError:
        raise ValueError("Статус: active, paused или archived") from None
