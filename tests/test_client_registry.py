from datetime import date

from openpyxl import Workbook

from src.integrations.client_registry import read_client_registry
from src.models import BillingType, Direction


def test_registry_keeps_one_legal_entity_across_multiple_contract_rows(tmp_path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Клиенты"
    sheet.append([])
    sheet.append([])
    sheet.append([])
    sheet.append([])
    sheet.append([
        "#", "Клиент", "Юрлицо", "Услуги", "Сумма в мес, ₽", "Дата договора",
        "Номер договора", "Статус", "Ответсвенный менеджер", "Ответственный сотрудник",
        "Асана", "рабочая группа в ТГ/Макс", "Адрес точки",
        "Собственник / руководитель", "ИНН компании", "январь", None,
    ])
    sheet.append([None] * 15 + ["счет", "акт/упд"])
    common = [None, "Учебный бренд", "ООО «УЧЕБНЫЙ КЛИЕНТ»"]
    sheet.append(common + [
        "SEO", 60000, date(2026, 9, 8), "26-09/02", "Активен", "Менеджер", "SEO специалист",
        None, None, "Учебный адрес", "Учебный руководитель", "0012345678", "выставлен", "подписан",
    ])
    sheet.append(common + [
        "Сайт", 180000, date(2026, 9, 29), "26-09/06", "Активен", "Менеджер", "Разработчик",
        None, None, "Учебный адрес", "Учебный руководитель", "0012345678", None, None,
    ])
    path = tmp_path / "registry.xlsx"
    workbook.save(path)

    rows = read_client_registry(
        path,
        service_directions={
            "SEO": Direction.TRAFFIC_JET,
            "Сайт": Direction.CHILLY_PEPPER,
        },
    )

    assert len(rows) == 2
    assert {row.inn for row in rows} == {"0012345678"}
    assert {row.contract_number for row in rows} == {"26-09/02", "26-09/06"}
    assert rows[0].billing_type == BillingType.MONTHLY
    assert rows[1].billing_type == BillingType.ONE_TIME
    assert len(rows[0].documents) == 2
