"""CRM form input and policies, independent of SEO/GEO commercial terms."""
from dataclasses import dataclass
import re

from src.integrations.contract_terms import ContractInputError
from src.integrations.seo_parties import seo_party_values

CRM_PAYMENT_REFERENCE = "По разделу 6 шаблона CRM"
CRM_PAYMENT_TERMS = (
    "100% предоплаты в течение 3 (трех) рабочих дней с момента подписания сторонами договора. "
    "Стоимость услуг — ежемесячная; продление договора только дополнительным соглашением."
)
CRM_NOTICE = (
    "CRM: 55 000 ₽ в месяц по образцу; сумму можно изменить в условиях. "
    "100% предоплата в течение 3 рабочих дней после подписания (раздел 6). "
    "Срок задаётся датами, продление — только дополнительным соглашением. "
    "Приложение содержит 6 этапов работ и до 8 креативов в месяц."
)
CRM_DETAILS_EXAMPLE = (
    "Город: укажите город\n"
    "Представитель заказчика: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Представитель исполнителя: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Суд: укажите наименование суда в предложном падеже"
)
CRM_LABELS = {"Город": "city", "Представитель заказчика": "customer_representative",
              "Представитель исполнителя": "executor_representative", "Суд": "court"}


@dataclass(frozen=True)
class CrmDetails:
    city: str
    customer_representative: str
    executor_representative: str
    court: str

    def __post_init__(self):
        for field in CRM_LABELS.values():
            value = getattr(self, field)
            if (not isinstance(value, str) or not value.strip() or len(value) > 1000
                    or any(c in value for c in ("\n", "\r", "{{", "}}"))):
                raise ContractInputError("Заполните четыре поля CRM без переносов строк и шаблонных скобок.")
            if "укажите" in value.casefold() or "ФИО в родительном падеже" in value:
                raise ContractInputError("Замените подсказки CRM фактическими данными.")
        city = re.sub(r"^(?:г\.\s*|город\s+)+", "", self.city.strip(), flags=re.I).strip()
        if not city:
            raise ContractInputError("Укажите город заключения договора CRM.")
        object.__setattr__(self, "city", city)
        # Correct the observed grammatical typo; do not guess other court names.
        object.__setattr__(self, "court", re.sub(r"\bгорода Краснодар\b", "города Краснодара", self.court.strip()))

    def values(self):
        return {"crm.city": self.city, "crm.court": self.court}

    def party_values(self, customer: dict, executor: dict):
        return seo_party_values(customer, executor, self, namespace="crm")


def parse_crm_details(text: str) -> CrmDetails:
    if len(text) > 6000:
        raise ContractInputError("Данные CRM: максимум 6000 символов.")
    data = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(":")
        key = CRM_LABELS.get(label.strip())
        if not sep or key is None or key in data:
            raise ContractInputError("Используйте четыре поля CRM по образцу, без повторений.")
        data[key] = value.strip()
    if set(data) != set(CRM_LABELS.values()):
        raise ContractInputError("Заполните город, представителей обеих сторон и суд.")
    return CrmDetails(**data)
