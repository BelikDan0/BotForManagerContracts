"""Conservative local routing; document contents never grant permissions."""
import re
from typing import Literal

DocumentKind = Literal["company_card", "contract", "unknown"]


def document_inns(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text).upper()
    return set(re.findall(r"ИНН(?:/КПП)?[:№]?([0-9]{12}|[0-9]{10})(?![0-9])", compact))


def detect_document_kind(text: str) -> DocumentKind:
    upper = text.upper()
    contract_title = re.search(r"^\s*ДОГОВОР\b", upper[:2000], re.MULTILINE)
    parties = re.search(r"\bЗАКАЗЧИК\b", upper) and re.search(r"\bИСПОЛНИТЕЛЬ\b", upper)
    if contract_title or parties or "РЕКВИЗИТЫ И ПОДПИСИ СТОРОН" in upper:
        return "contract"
    inns = document_inns(text)
    fields = sum(bool(re.search(pattern, upper)) for pattern in (
        r"\bКПП\b", r"\bОГРН(?:ИП)?\b", r"\bБИК\b", r"\bАДРЕС\b",
    ))
    if len(inns) == 1 and fields >= 2:
        return "company_card"
    return "unknown"
