"""SEO party clauses for either individual entrepreneurs or legal entities."""
from src.integrations.contract_terms import ContractInputError
from src.integrations.template_import import NS, paragraph_text, replace_text


def seo_party_values(customer: dict, executor: dict, details, *, namespace: str = "seo") -> dict[str, str]:
    from src.integrations.contract_templates import validate_seo_card

    result = {}
    for prefix, card, representative, role in (
        ("client", customer, details.customer_representative, "Заказчик"),
        ("executor", executor, details.executor_representative, "Исполнитель"),
    ):
        validate_seo_card(card, customer=prefix == "client", label=namespace.upper())
        ip = len(card["inn"]) == 12
        representative = representative.strip()
        if not ip and (not representative or representative.casefold() == "лично"):
            raise ContractInputError(f"{role}: укажите полную фразу представителя с основанием полномочий.")
        registration = "ОГРНИП" if ip else "ОГРН"
        identifiers = f"{registration} {card['ogrn']}, ИНН {card['inn']}"
        inn_details = f"ИНН: {card['inn']}" if ip else f"ИНН/КПП: {card['inn']} / {card['kpp']}"
        if not ip:
            identifiers += f", КПП {card['kpp']}"
        preamble = f"{card['legal_entity_name']} ({identifiers})"
        if representative and representative.casefold() != "лично":
            preamble += ", в лице " + representative
        # A neutral designation avoids guessing the grammatical gender of a name.
        preamble += f", далее — «{role}»"
        result.update({f"{namespace}.{prefix}_preamble": preamble,
                       f"{namespace}.{prefix}_ogrn_label": registration + ":",
                       f"{namespace}.{prefix}_inn_details": inn_details})
    return result


def adapt_seo_party_fields(root) -> None:
    """Upgrade the original SEO fields, including configured copies, in memory.

    The source template and its fingerprint remain unchanged. Only party clauses
    and the labels of registration identifiers are adapted; service terms stay intact.
    """
    executor = ("{{ executor.name }} (ОГРН {{ executor.ogrn }}, ИНН {{ executor.inn }}, "
                "КПП {{ executor.kpp }}), в лице {{ seo.executor_representative }}, "
                "именуемое в дальнейшем «Исполнитель»")
    customer = ("{{ client.name }}, ИНН {{ client.inn }}, ОГРНИП {{ client.ogrn }}, "
                "{{ seo.customer_reference }} в дальнейшем «Заказчик»")
    for paragraph in root.findall(".//w:p", NS):
        # Match the known form explicitly instead of modifying arbitrary custom prose.
        replace_text(paragraph, executor, "{{ seo.executor_preamble }}")
        replace_text(paragraph, customer, "{{ seo.client_preamble }}")
        if "ОГРНИП: {{ client.ogrn }}" in paragraph_text(paragraph):
            replace_text(paragraph, "ОГРНИП:", "{{ seo.client_ogrn_label }}")
            replace_text(paragraph, "ИНН: {{ client.inn }}", "{{ seo.client_inn_details }}")
        if "ОГРН: {{ executor.ogrn }}" in paragraph_text(paragraph):
            replace_text(paragraph, "ОГРН:", "{{ seo.executor_ogrn_label }}")
            replace_text(paragraph, "ИНН/КПП: {{ executor.inn }} / {{ executor.kpp }}", "{{ seo.executor_inn_details }}")


def adapt_geo_party_fields(root) -> None:
    """Adapt the original legal-entity GEO form, including configured copies."""
    for paragraph in root.findall('.//w:p', NS):
        for prefix, representative, role in (('executor', 'executor', 'Исполнитель'), ('client', 'customer', 'Заказчик')):
            clause = (f'{{{{ {prefix}.name }}}} (ОГРН {{{{ {prefix}.ogrn }}}}, ИНН {{{{ {prefix}.inn }}}}, '
                      f'КПП {{{{ {prefix}.kpp }}}}), в лице {{{{ geo.{representative}_representative }}}}, '
                      f'именуемое в дальнейшем «{role}»')
            replace_text(paragraph, clause, f'{{{{ geo.{prefix}_preamble }}}}')
            if f'ОГРН: {{{{ {prefix}.ogrn }}}}' in paragraph_text(paragraph):
                replace_text(paragraph, 'ОГРН:', f'{{{{ geo.{prefix}_ogrn_label }}}}')
                replace_text(paragraph, f'ИНН/КПП: {{{{ {prefix}.inn }}}} / {{{{ {prefix}.kpp }}}}',
                             f'{{{{ geo.{prefix}_inn_details }}}}')
