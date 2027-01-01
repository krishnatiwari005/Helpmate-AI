"""PostgreSQL-backed reminder delivery worker.

Run a worker separately with ``python main.py reminder-worker``. Reminder rows
are the durable queue; row locks and a persisted lease coordinate workers.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from .db_models import Reminder, User
from .email_service import EmailDeliveryError, email_is_configured, send_reminder_email

POLL_SECONDS = 5
BATCH_SIZE = 20
CLAIM_LEASE = timedelta(minutes=2)
MAX_DELIVERY_ATTEMPTS = 8
NOT_CONFIGURED_RECHECK = timedelta(minutes=5)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _display_time(remind_at: datetime, timezone_name: str | None) -> str:
    if not timezone_name:
        local = remind_at.astimezone(UTC)
        hour = local.strftime("%I").lstrip("0") or "12"
        return f"{local:%B} {local.day}, {local:%Y} at {hour}:{local:%M} {local:%p} UTC"
    try:
        local = remind_at.astimezone(ZoneInfo(timezone_name))
    except ZoneInfoNotFoundError:
        local = remind_at.astimezone(UTC)
        return f"{local:%B %d, %Y at %H:%M} UTC"
    return f"{local:%B} {local.day}, {local:%Y} at {local:%H:%M} {timezone_name}"


def process_due_reminders(
    session_factory: sessionmaker[Session] | None = None,
    *,
    sender: Callable[..., None] = send_reminder_email,
) -> int:
    """Claim and process one due batch; safe to call from multiple workers."""
    from .database import get_session_factory

    factory = session_factory or get_session_factory()
    now = _now_utc()
    session = factory()
    try:
        due = session.scalars(
            select(Reminder)
            .where(
                Reminder.status == "pending",
                Reminder.remind_at <= now,
                Reminder.delivery_status.in_(
                    ("scheduled", "retrying", "not_configured", "sending")
                ),
                or_(Reminder.next_attempt_at.is_(None), Reminder.next_attempt_at <= now),
                or_(
                    Reminder.delivery_claim_expires_at.is_(None),
                    Reminder.delivery_claim_expires_at <= now,
                ),
            )
            .order_by(Reminder.remind_at.asc(), Reminder.id.asc())
            .limit(BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()

        if not due:
            return 0

        claimed: list[tuple[int, int, str, str, str, str | None]] = []
        configured = email_is_configured()
        for reminder in due:
            if not configured:
                reminder.delivery_status = "not_configured"
                reminder.last_delivery_error_category = "smtp_not_configured"
                reminder.next_attempt_at = now + NOT_CONFIGURED_RECHECK
                reminder.delivery_claim_expires_at = None
                continue

            user = session.get(User, reminder.user_id)
            if user is None or not user.is_active:
                reminder.delivery_status = "failed"
                reminder.last_delivery_error_category = "recipient_unavailable"
                reminder.next_attempt_at = None
                reminder.delivery_claim_expires_at = None
                continue

            reminder.delivery_status = "sending"
            reminder.delivery_attempt_count += 1
            reminder.delivery_claim_expires_at = now + CLAIM_LEASE
            claimed.append(
                (
                    reminder.id,
                    reminder.delivery_attempt_count,
                    user.email,
                    user.name,
                    reminder.title,
                    reminder.timezone_name or user.timezone_name,
                )
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    for reminder_id, attempt, email, name, title, timezone_name in claimed:
        lookup = factory()
        try:
            row = lookup.get(Reminder, reminder_id)
            if row is None or row.delivery_status != "sending":
                continue
            scheduled = row.remind_at
            sender(
                email,
                name,
                title,
                _display_time(scheduled, timezone_name),
                reminder_id=reminder_id,
                delivery_key=scheduled.astimezone(UTC).isoformat(),
            )
            row.delivery_status = "delivered"
            row.delivered_at = _now_utc()
            row.next_attempt_at = None
            row.delivery_claim_expires_at = None
            row.last_delivery_error_category = None
            lookup.commit()
        except EmailDeliveryError as exc:
            lookup.rollback()
            _record_failure(factory, reminder_id, attempt, exc.category, exc.retryable)
        except Exception:
            lookup.rollback()
            _record_failure(factory, reminder_id, attempt, "delivery_unexpected_error", True)
        finally:
            lookup.close()
    return len(claimed)


def _record_failure(
    session_factory: sessionmaker[Session],
    reminder_id: int,
    attempt: int,
    category: str,
    retryable: bool,
) -> None:
    session = session_factory()
    try:
        reminder = session.get(Reminder, reminder_id)
        if reminder is None or reminder.delivery_status != "sending":
            return
        reminder.last_delivery_error_category = category[:48]
        reminder.delivery_claim_expires_at = None
        if retryable and attempt < MAX_DELIVERY_ATTEMPTS:
            delay_seconds = min(60 * (2 ** min(attempt - 1, 6)), 3600)
            reminder.delivery_status = "retrying"
            reminder.next_attempt_at = _now_utc() + timedelta(seconds=delay_seconds)
        else:
            reminder.delivery_status = "failed"
            reminder.next_attempt_at = None
        session.commit()
        logger.warning(
            "Reminder delivery attempt ended: reminder_id={} category={} retryable={}",
            reminder_id,
            category,
            retryable,
        )
    except Exception:
        session.rollback()
        logger.error("Could not persist reminder delivery state: reminder_id={}", reminder_id)
    finally:
        session.close()


def run_reminder_worker() -> None:
    """Poll PostgreSQL indefinitely; each batch is independently committed."""
    logger.info("Starting PostgreSQL reminder worker")
    while True:
        try:
            processed = process_due_reminders()
        except Exception:
            logger.error("Reminder worker batch failed: category=worker_batch_error")
            processed = 0
        if processed == 0:
            time.sleep(POLL_SECONDS)
