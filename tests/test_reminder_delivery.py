from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import api
from src.voice_agent.database import get_session_factory, reset_database
from src.voice_agent.db_models import Reminder, User
from src.voice_agent.email_service import EmailDeliveryError
from src.voice_agent.reminder_worker import process_due_reminders
from tests.postgres_test_utils import (
    create_temp_schema,
    database_url_for_schema,
    drop_temp_schema,
)


class ReminderDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.environment = patch.dict(
            os.environ,
            {
                "HELPMATE_JWT_SECRET": "reminder-tests-secret-long-enough",
                "HELPMATE_SERVICE_TOKEN": "reminder-tests-service-token",
            },
        )
        cls.environment.start()
        cls.schema = create_temp_schema()

    @classmethod
    def tearDownClass(cls) -> None:
        reset_database()
        drop_temp_schema(cls.schema)
        cls.environment.stop()

    def setUp(self) -> None:
        reset_database()
        self.schema_environment = patch.dict(
            os.environ,
            {
                "DATABASE_URL": database_url_for_schema(self.schema),
                "HELPMATE_TEST_SCHEMA": self.schema,
            },
        )
        self.schema_environment.start()
        self.factory = get_session_factory()
        self.user_id = self._create_user("reminder@example.com", "America/New_York")

    def tearDown(self) -> None:
        session = self.factory()
        try:
            session.query(User).filter(User.id == self.user_id).delete()
            session.commit()
        finally:
            session.close()
            reset_database()
            self.schema_environment.stop()

    def _create_user(self, email: str, timezone_name: str) -> int:
        session = get_session_factory()()
        try:
            now = datetime.now(UTC)
            user = User(
                name="Reminder Test",
                email=email,
                password_hash="test-only-hash",
                email_verified=False,
                is_active=True,
                timezone_name=timezone_name,
                created_at=now,
                updated_at=now,
            )
            session.add(user)
            session.commit()
            return user.id
        finally:
            session.close()

    def _create_reminder(
        self,
        *,
        remind_at: datetime,
        delivery_status: str = "scheduled",
        claim_expires_at: datetime | None = None,
    ) -> int:
        session = self.factory()
        try:
            row = Reminder(
                title="Review the report",
                remind_at=remind_at,
                timezone_name="America/New_York",
                status="pending",
                delivery_status=delivery_status,
                delivery_attempt_count=0,
                delivery_claim_expires_at=claim_expires_at,
                created_at=datetime.now(UTC),
                user_id=self.user_id,
            )
            session.add(row)
            session.commit()
            return row.id
        finally:
            session.close()

    def _reminder(self, reminder_id: int) -> Reminder:
        session = self.factory()
        try:
            row = session.get(Reminder, reminder_id)
            assert row is not None
            session.expunge(row)
            return row
        finally:
            session.close()

    def test_due_reminder_delivers_once_and_future_reminder_waits(self) -> None:
        due_id = self._create_reminder(remind_at=datetime.now(UTC) - timedelta(seconds=1))
        future_id = self._create_reminder(remind_at=datetime.now(UTC) + timedelta(hours=1))
        sent: list[tuple[str, int]] = []

        def sender(
            email: str,
            _name: str,
            _title: str,
            _time: str,
            *,
            reminder_id: int,
            **_kwargs,
        ) -> None:
            sent.append((email, reminder_id))

        with patch("src.voice_agent.reminder_worker.email_is_configured", return_value=True):
            self.assertEqual(process_due_reminders(self.factory, sender=sender), 1)
            self.assertEqual(process_due_reminders(self.factory, sender=sender), 0)

        self.assertEqual(sent, [("reminder@example.com", due_id)])
        self.assertEqual(self._reminder(due_id).delivery_status, "delivered")
        self.assertEqual(self._reminder(future_id).delivery_status, "scheduled")

    def test_temporary_failure_retries_and_permanent_failure_stops(self) -> None:
        retry_id = self._create_reminder(remind_at=datetime.now(UTC) - timedelta(seconds=1))
        permanent_id = self._create_reminder(remind_at=datetime.now(UTC) - timedelta(seconds=1))
        calls = 0

        def temporary_sender(*_args, reminder_id: int, **_kwargs) -> None:
            nonlocal calls
            if reminder_id == permanent_id:
                raise EmailDeliveryError("smtp_permanent_rejection", retryable=False)
            calls += 1
            if calls == 1:
                raise EmailDeliveryError("smtp_connection_failure", retryable=True)

        with patch("src.voice_agent.reminder_worker.email_is_configured", return_value=True):
            process_due_reminders(self.factory, sender=temporary_sender)
            row = self._reminder(retry_id)
            self.assertEqual(row.delivery_status, "retrying")
            session = self.factory()
            try:
                row = session.get(Reminder, retry_id)
                assert row is not None
                row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
                session.commit()
            finally:
                session.close()
            process_due_reminders(self.factory, sender=temporary_sender)

        self.assertEqual(self._reminder(retry_id).delivery_status, "delivered")
        self.assertEqual(self._reminder(retry_id).delivery_attempt_count, 2)
        self.assertEqual(self._reminder(permanent_id).delivery_status, "failed")

    def test_unconfigured_smtp_never_marks_due_reminder_delivered(self) -> None:
        reminder_id = self._create_reminder(remind_at=datetime.now(UTC) - timedelta(seconds=1))
        with patch("src.voice_agent.reminder_worker.email_is_configured", return_value=False):
            self.assertEqual(process_due_reminders(self.factory, sender=lambda *_a, **_k: None), 0)
        row = self._reminder(reminder_id)
        self.assertEqual(row.delivery_status, "not_configured")
        self.assertIsNone(row.delivered_at)
        self.assertEqual(row.last_delivery_error_category, "smtp_not_configured")

    def test_expired_delivery_lease_is_recovered_after_worker_restart(self) -> None:
        reminder_id = self._create_reminder(
            remind_at=datetime.now(UTC) - timedelta(seconds=1),
            delivery_status="sending",
            claim_expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        sent: list[int] = []
        with patch("src.voice_agent.reminder_worker.email_is_configured", return_value=True):
            process_due_reminders(
                self.factory,
                sender=lambda *_a, reminder_id, **_k: sent.append(reminder_id),
            )
        self.assertEqual(sent, [reminder_id])
        self.assertEqual(self._reminder(reminder_id).delivery_status, "delivered")

    def test_wall_time_conversion_requires_timezone_and_rejects_dst_gaps(self) -> None:
        with self.assertRaisesRegex(api.HTTPException, "Set your timezone"):
            api._normalize_reminder_datetime("2030-01-02T09:30", None)
        with self.assertRaisesRegex(api.HTTPException, "does not exist"):
            api._normalize_reminder_datetime("2027-03-14T02:30", "America/New_York")
        utc_time = api._normalize_reminder_datetime("2027-03-14T03:30", "America/New_York")
        self.assertEqual(utc_time.isoformat(), "2027-03-14T07:30:00+00:00")


if __name__ == "__main__":
    unittest.main()
