"""Offline example: python3 -m examples.google_sheets_sync.

For the configured Google table use GoogleSheetsAdapter.from_settings(settings).
Supply DTOs selected and confirmed by your application service, never sheet data.
"""
import asyncio
import logging

from src.integrations.google_sheets_adapter import GoogleSheetsAdapter, TABS


async def main() -> None:
    """Demonstrate full export and idempotent row updates without Google writes."""
    columns = {tab: ("id", "name") for tab in TABS}
    adapter = GoogleSheetsAdapter(columns=columns, mock=True)
    snapshot = {tab: [] for tab in TABS}
    snapshot["Проекты"] = [{"id": 101, "name": "Пример проекта"}]
    await adapter.rebuild_all(snapshot)
    await adapter.upsert_row("Проекты", {"id": 101, "name": "Обновлённое название"})
    await adapter.upsert_rows("Проекты", [{"id": 102, "name": "Второй проект"}])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
