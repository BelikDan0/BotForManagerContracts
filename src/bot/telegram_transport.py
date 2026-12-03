"""Cosmetic callback replies must not gate authorization or document actions."""
import logging

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import ExceptionTypeFilter
from aiogram.types import ErrorEvent

from src.integrations.callback_ack import acknowledge

logger = logging.getLogger(__name__)


async def answer_callback(callback, *args, **kwargs):
    return await acknowledge(callback, *args, retryable_errors=(TelegramNetworkError,),
                             ignored_errors=(TelegramBadRequest,), **kwargs)


def telegram_errors_router():
    router = Router(name="telegram_connection_errors")

    @router.error(ExceptionTypeFilter(TelegramNetworkError))
    async def network_error(event: ErrorEvent):
        # The connection is unavailable, so another error message would fail as
        # well. Do not replay the update: an earlier DB commit may have succeeded.
        logger.error("Telegram connection unavailable update=%s method=%s; check api.telegram.org:443 and reopen the object after reconnecting",
                     event.update.update_id, type(event.exception.method).__name__)

    return router
