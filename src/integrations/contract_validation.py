"""Cross-party checks before accepting requisites or generating documents."""
from typing import TYPE_CHECKING

from src.integrations.contract_terms import ContractInputError

if TYPE_CHECKING:
    from src.integrations.company_card import CompanyDetails


def validate_parties(customer: "CompanyDetails", executor: "CompanyDetails") -> None:
    if customer.inn and customer.inn == executor.inn:
        raise ContractInputError("Заказчик и исполнитель имеют одинаковый ИНН. Проверьте выбранные карточки.")
    customer_bank, executor_bank = customer.bank_details, executor.bank_details
    if (customer_bank and executor_bank and customer_bank.account
            and customer_bank.account == executor_bank.account):
        raise ContractInputError(
            "У заказчика и исполнителя одинаковый расчётный счёт. "
            "Проверьте карточки обеих сторон и исправьте реквизиты перед созданием договора."
        )
