"""Retry Telegram delivery without replaying payment accounting."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import or_, select, text

from src.models import InvoiceAndPayment, PaymentNotification, PaymentRecordStatus, Project, User, UserRole
from src.services.audit import add_audit

logger = logging.getLogger(__name__)


class PaymentNotificationWorker:
    def __init__(self, sessions, bot):
        self.sessions, self.bot = sessions, bot

    async def run_once(self):
        async with self.sessions.begin() as session:
            now = datetime.now(timezone.utc)
            # Serialize against bank posting and settlement before locking recipients/outbox.
            if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 3)')):
                return False
            candidate = (await session.execute(select(PaymentNotification.id,PaymentNotification.user_id,PaymentNotification.project_id).where(
                PaymentNotification.status == 'pending',
                or_(PaymentNotification.next_attempt_at.is_(None), PaymentNotification.next_attempt_at <= now)
            ).order_by(PaymentNotification.id).limit(1))).first()
            if candidate is None:
                return False
            # The same user -> project -> outbox order as owner settlement avoids lock inversion.
            user = await session.get(User, candidate.user_id, with_for_update=True)
            project = await session.get(Project, candidate.project_id, with_for_update=True) if candidate.project_id else None
            job = await session.scalar(select(PaymentNotification).where(PaymentNotification.id==candidate.id,
                PaymentNotification.status=='pending',or_(PaymentNotification.next_attempt_at.is_(None),PaymentNotification.next_attempt_at<=now))
                .with_for_update(skip_locked=True))
            if job is None:
                return False
            allowed = user and user.is_active and (user.role == UserRole.OWNER or
                (job.kind != 'review' and project and
                 (user.role == UserRole.PM or (user.role == UserRole.SALES and project.assigned_sales_id == user.id))))
            payment = await session.get(InvoiceAndPayment, job.payment_id)
            resolved_review = job.kind == 'review' and (payment.status != PaymentRecordStatus.MANUAL_REVIEW or
                (payment.distribution_json or {}).get('rejected'))
            if job.kind == 'confirmed' and payment.status == PaymentRecordStatus.REFUNDED:
                job.status, code = 'cancelled', 'payment_already_refunded'
            elif resolved_review:
                job.status, code = 'cancelled', 'review_already_resolved'
            elif not allowed:
                job.status = 'cancelled'
                code = 'access_revoked'
            else:
                job.attempts += 1
                try:
                    await self.bot.send_message(user.telegram_id, job.body, parse_mode=None)
                    job.status, job.error_code, code = 'sent', None, 'ok'
                except Exception as error:
                    # Never persist exceptions containing Telegram token URLs.
                    code = 'telegram_delivery_failed'
                    job.error_code = code
                    job.status = 'failed' if job.attempts >= 8 else 'pending'
                    retry_after = getattr(error, 'retry_after', 0)
                    delay = max(min(3600, 5 * 2 ** job.attempts), retry_after if isinstance(retry_after, (int, float)) else 0)
                    job.next_attempt_at = now + timedelta(seconds=delay)
                    logger.warning('Payment notification id=%s error=%s', job.id, type(error).__name__)
            add_audit(session, actor=None, actor_telegram_id=None, target_entity='payment_notifications',
                      target_id=job.id, action='payment_notification_delivery', reason=code, result=job.status)
        return True

    async def run(self, stop):
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except Exception as error:
                logger.error('Payment notification worker error=%s', type(error).__name__)
                worked = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=.2 if worked else 5)
            except TimeoutError:
                pass
