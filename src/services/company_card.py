import asyncio
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.integrations.company_card import CompanyCardError, CompanyCardExtractor, CompanyDetails, ExtractionParty, PARTY_LABELS
from src.models import User, UserRole
from src.services.audit import add_audit
from src.integrations.company_card import read_company_card
from src.integrations.document_kind import DocumentKind, detect_document_kind
from src.integrations.contract_terms import find_contract_excerpts


def can_extract_card(user: User | None, *, open_test_mode: bool) -> bool:
    if user is None:
        return open_test_mode
    return user.is_active and user.role in (UserRole.OWNER, UserRole.PM, UserRole.SALES)


class CompanyCardService:
    """Preview uploaded cards only; no project data is queried or modified."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], extractor: CompanyCardExtractor,
                 *, open_test_mode: bool = False):
        self.sessions = sessions
        self.extractor = extractor
        self.open_test_mode = open_test_mode

    async def detect(self, telegram_id: int, path: str | Path) -> DocumentKind:
        if not await self._check_and_audit(telegram_id, "allowed", "detect_requested"):
            raise CompanyCardError("Доступ запрещён")
        try:
            text = await asyncio.to_thread(read_company_card, path, self.extractor.settings)
            kind = detect_document_kind(text)
        except Exception:
            await self._check_and_audit(telegram_id, "failed", "detect_failed")
            raise
        if not await self._check_and_audit(telegram_id, "success", f"detected:{kind}"):
            raise CompanyCardError("Доступ запрещён")
        return kind

    async def _check_and_audit(self, telegram_id: int, result: str, reason: str) -> bool:
        async with self.sessions.begin() as session:
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
            allowed = can_extract_card(user, open_test_mode=self.open_test_mode)
            add_audit(
                session, actor=user, actor_telegram_id=telegram_id,
                target_entity="company_card", target_id=None, action="extract_preview",
                reason=reason if allowed else "insufficient_access",
                result=result if allowed else "denied",
            )
            return allowed

    async def extract(self, telegram_id: int, path: str | Path, *, party: ExtractionParty = "company") -> CompanyDetails:
        if party not in PARTY_LABELS:
            raise CompanyCardError("Некорректный выбор стороны")
        if not await self._check_and_audit(telegram_id, "allowed", f"preview_requested:{party}"):
            raise CompanyCardError("Доступ запрещён")
        try:
            details = await self.extractor.extract_file(path, party=party)
        except Exception:
            await self._check_and_audit(telegram_id, "failed", "extraction_failed")
            raise
        if not await self._check_and_audit(telegram_id, "success", f"preview_completed:{party}"):
            raise CompanyCardError("Доступ запрещён")
        return details

    async def search_contract(self, telegram_id: int, path: str | Path, query: str):
        if not await self._check_and_audit(telegram_id, "allowed", "contract_read_requested"):
            raise CompanyCardError("Доступ запрещён")
        try:
            text = await asyncio.to_thread(read_company_card, path, self.extractor.settings)
            excerpts = await asyncio.to_thread(find_contract_excerpts, text, query)
        except Exception:
            await self._check_and_audit(telegram_id, "failed", "contract_read_failed")
            raise
        if not await self._check_and_audit(telegram_id, "success", "contract_read_completed"):
            raise CompanyCardError("Доступ запрещён")
        return excerpts
