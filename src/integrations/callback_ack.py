"""Bounded best-effort acknowledgment; never retry the business handler."""
import asyncio
import logging

logger = logging.getLogger(__name__)


async def acknowledge(callback, *args, retryable_errors=(), ignored_errors=(),
                      timeout=3.0, attempts=2, pause=0.2, **kwargs):
    if not 1 <= attempts <= 3 or timeout <= 0 or pause < 0:
        raise ValueError("Invalid callback acknowledgment limits")
    for attempt in range(attempts):
        try:
            await asyncio.wait_for(callback.answer(*args, **kwargs), timeout=timeout)
            return True
        except ignored_errors as error:
            # Expired callback queries cannot be acknowledged, but their handlers
            # still recheck authorization, nonces, versions and entity state.
            logger.warning("Telegram callback acknowledgment rejected error=%s", type(error).__name__)
            return False
        except (TimeoutError, *retryable_errors) as error:
            # Do not log exception text, method payload or request URLs/tokens.
            logger.warning("Telegram callback acknowledgment unavailable error=%s attempt=%d", type(error).__name__, attempt + 1)
            if attempt + 1 < attempts:
                await asyncio.sleep(pause)
    return False
