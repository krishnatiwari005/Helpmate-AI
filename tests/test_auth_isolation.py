from __future__ import annotations

import os
import asyncio
import unittest
from unittest.mock import patch
from datetime import timedelta

import httpx
import jwt
from fastapi import HTTPException
from sqlalchemy import select

import api
from src.voice_agent.agent import extract_voice_session_token
from src.voice_agent.database import get_session_factory, reset_database
from src.voice_agent.db_models import AccountRecoveryToken, RefreshToken, User
from tests.postgres_test_utils import (
    create_temp_schema,
    database_url_for_schema,
    drop_temp_schema,
)
from types import SimpleNamespace


class AuthIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        api._rate_limiter.reset()
        self.schema = create_temp_schema()
        self.environment = patch.dict(
            os.environ,
            {
                "DATABASE_URL": database_url_for_schema(self.schema),
                "HELPMATE_TEST_SCHEMA": self.schema,
                "HELPMATE_JWT_SECRET": "test-auth-secret-that-is-long-enough",
                "HELPMATE_SERVICE_TOKEN": "test-service-token",
                "HELPMATE_ACCESS_TOKEN_EXPIRE_MINUTES": "15",
                "HELPMATE_REFRESH_TOKEN_EXPIRE_DAYS": "7",
                "HELPMATE_COOKIE_SECURE": "false",
                "HELPMATE_COOKIE_SAMESITE": "lax",
                "HELPMATE_LOGIN_RATE_LIMIT": "100",
                "HELPMATE_REGISTER_RATE_LIMIT": "100",
                "HELPMATE_REFRESH_RATE_LIMIT": "100",
            },
        )
        self.environment.start()
        reset_database()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        reset_database()
        self.environment.stop()
        drop_temp_schema(self.schema)

    def test_extract_voice_session_token_from_plain_websocket_query(self) -> None:
        websocket_url = SimpleNamespace(
            query="token=runner-value"
        )
        runner_args = SimpleNamespace(
            body=None,
            websocket=SimpleNamespace(url=websocket_url),
        )
        self.assertEqual(
            extract_voice_session_token(runner_args),
            "runner-value",
        )

    def test_missing_voice_runner_token_is_rejected_by_extraction(self) -> None:
        websocket_url = SimpleNamespace(query="")
        runner_args = SimpleNamespace(
            body=None,
            websocket=SimpleNamespace(url=websocket_url),
        )
        self.assertIsNone(extract_voice_session_token(runner_args))

    async def register(
        self,
        name: str,
        email: str,
        password: str = "ValidPassword123",
    ) -> tuple[int, httpx.Response]:
        response = await self.client.post(
            "/api/auth/register",
            json={
                "name": name,
                "email": email,
                "password": password,
                "timezone_name": "Asia/Kolkata",
            },
        )
        return response.status_code, response

    async def register_and_login(
        self,
        name: str,
        email: str,
        password: str = "ValidPassword123",
    ) -> tuple[int, httpx.Response]:
        status, response = await self.register(name, email, password)
        if status != 201:
            return status, response
        login = await self.client.post(
            "/api/auth/login",
            json={"email": email, "password": password},
        )
        return status, login

    async def test_registration_login_duplicate_and_validation(self) -> None:
        status, registration = await self.register("User A", "UserA@Example.com")
        self.assertEqual(status, 201)
        profile = registration.json()["user"]
        self.assertEqual(profile["email"], "usera@example.com")
        self.assertNotIn("password_hash", profile)
        self.assertNotIn("email_verified", profile)
        self.assertNotIn("access_token", registration.json())
        self.assertNotIn("helpmate_refresh", registration.cookies)

        immediate_login = await self.client.post(
            "/api/auth/login",
            json={"email": "USERA@example.com", "password": "ValidPassword123"},
        )
        self.assertEqual(immediate_login.status_code, 200)
        db = get_session_factory()()
        try:
            user = db.scalar(select(User).where(User.email == "usera@example.com"))
            self.assertIsNotNone(user)
            self.assertFalse(user.email_verified)
        finally:
            db.close()

        db = get_session_factory()()
        try:
            user = db.scalar(select(User).where(User.email == "usera@example.com"))
            assert user is not None
            user.email_verified = False
            db.commit()
        finally:
            db.close()

        duplicate_status, duplicate = await self.register("Another", "usera@example.com")
        self.assertEqual(duplicate_status, 409)
        self.assertIn("email", duplicate.text.lower())

        weak_status, _ = await self.register("Weak", "weak@example.com", "password")
        self.assertEqual(weak_status, 400)

        short_status, short_response = await self.register(
            "Short",
            "short@example.com",
            "Ab1",
        )
        self.assertEqual(short_status, 400)
        self.assertIn("at least 10 characters", short_response.text)

        invalid_status, _ = await self.register("Invalid", "not-an-email")
        self.assertEqual(invalid_status, 422)

        login = await self.client.post(
            "/api/auth/login",
            json={"email": "USERA@example.com", "password": "ValidPassword123"},
        )
        self.assertEqual(login.status_code, 200)
        wrong_login = await self.client.post(
            "/api/auth/login",
            json={"email": "usera@example.com", "password": "WrongPassword123"},
        )
        self.assertEqual(wrong_login.status_code, 401)

    async def test_refresh_rotation_logout_and_invalid_access_tokens(self) -> None:
        status, registration = await self.register_and_login("User A", "refresh@example.com")
        self.assertEqual(status, 201)
        first_refresh = registration.cookies["helpmate_refresh"]
        csrf = registration.cookies["helpmate_csrf"]
        access_token = registration.json()["access_token"]

        invalid = await self.client.get(
            "/api/auth/me",
            headers={"Authorization": "Bearer definitely-invalid"},
        )
        self.assertEqual(invalid.status_code, 401)

        expired_token = jwt.encode(
            {
                "sub": "1",
                "type": "access",
                "iat": 1,
                "exp": 2,
            },
            "test-auth-secret-that-is-long-enough",
            algorithm="HS256",
        )
        expired = await self.client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {expired_token}"},
        )
        self.assertEqual(expired.status_code, 401)

        first_refresh_response = await self.client.post(
            "/api/auth/refresh",
            cookies={
                "helpmate_refresh": first_refresh,
                "helpmate_csrf": csrf,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(first_refresh_response.status_code, 200)
        second_refresh = first_refresh_response.cookies["helpmate_refresh"]
        second_csrf = first_refresh_response.cookies["helpmate_csrf"]

        reused = await self.client.post(
            "/api/auth/refresh",
            cookies={
                "helpmate_refresh": first_refresh,
                "helpmate_csrf": second_csrf,
            },
            headers={"X-CSRF-Token": second_csrf},
        )
        self.assertEqual(reused.status_code, 401)

        logout = await self.client.post(
            "/api/auth/logout",
            cookies={
                "helpmate_refresh": second_refresh,
                "helpmate_csrf": second_csrf,
            },
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-CSRF-Token": second_csrf,
            },
        )
        self.assertEqual(logout.status_code, 200)
        self.assertTrue(logout.json()["logged_out"])
        access_after_logout = await self.client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(access_after_logout.status_code, 401)

        revoked = await self.client.post(
            "/api/auth/refresh",
            cookies={
                "helpmate_refresh": second_refresh,
                "helpmate_csrf": second_csrf,
            },
            headers={"X-CSRF-Token": second_csrf},
        )
        self.assertEqual(revoked.status_code, 401)

    async def test_concurrent_refresh_consumes_token_once(self) -> None:
        status, registration = await self.register_and_login("Concurrent User", "concurrent@example.com")
        self.assertEqual(status, 201)
        refresh = registration.cookies["helpmate_refresh"]
        csrf = registration.cookies["helpmate_csrf"]

        async def rotate() -> httpx.Response:
            return await self.client.post(
                "/api/auth/refresh",
                cookies={"helpmate_refresh": refresh, "helpmate_csrf": csrf},
                headers={"X-CSRF-Token": csrf},
            )

        first, second = await asyncio.gather(rotate(), rotate())
        self.assertEqual(sorted([first.status_code, second.status_code]), [200, 401])

        db = get_session_factory()()
        try:
            active_tokens = db.scalars(
                select(RefreshToken).where(
                    RefreshToken.user_id == registration.json()["user"]["id"],
                    RefreshToken.revoked_at.is_(None),
                )
            ).all()
            self.assertEqual(len(active_tokens), 1)
        finally:
            db.close()

    async def test_cookie_flags_csrf_origin_and_voice_session_revoke(self) -> None:
        with patch.dict(
            os.environ,
            {
                "HELPMATE_COOKIE_SECURE": "true",
                "HELPMATE_COOKIE_SAMESITE": "strict",
                "HELPMATE_FRONTEND_ORIGINS": "https://app.example.com",
            },
        ):
            status, registration = await self.register_and_login("Cookie User", "cookie@example.com")
            self.assertEqual(status, 201)
            set_cookie = registration.headers["set-cookie"].lower()
            self.assertIn("httponly", set_cookie)
            self.assertIn("secure", set_cookie)
            self.assertIn("samesite=strict", set_cookie)

            csrf = registration.cookies["helpmate_csrf"]
            refresh = registration.cookies["helpmate_refresh"]
            access_token = registration.json()["access_token"]

            rejected_refresh = await self.client.post(
                "/api/auth/refresh",
                cookies={"helpmate_refresh": refresh},
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(rejected_refresh.status_code, 403)

            missing_csrf = await self.client.post(
                "/api/auth/refresh",
                cookies={"helpmate_refresh": refresh},
                headers={"Origin": "https://app.example.com"},
            )
            self.assertEqual(missing_csrf.status_code, 403)

            valid_csrf = await self.client.post(
                "/api/auth/refresh",
                cookies={
                    "helpmate_refresh": refresh,
                    "helpmate_csrf": csrf,
                },
                headers={
                    "Origin": "https://app.example.com",
                    "X-CSRF-Token": csrf,
                },
            )
            self.assertEqual(valid_csrf.status_code, 200)

            voice = await self.client.post(
                "/api/voice/session",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            self.assertEqual(voice.status_code, 200)
            session_token = voice.json()["session_token"]
            bind = await self.client.post(
                "/api/voice/session/bind",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"session_token": session_token, "runner_token": "runner-a"},
            )
            self.assertEqual(bind.status_code, 200)

            status_b, registration_b = await self.register_and_login("Other Cookie User", "cookie-b@example.com")
            self.assertEqual(status_b, 201)
            access_token_b = registration_b.json()["access_token"]
            cross_revoke = await self.client.post(
                "/api/voice/session/revoke",
                headers={"Authorization": f"Bearer {access_token_b}"},
                json={"session_token": session_token},
            )
            self.assertEqual(cross_revoke.status_code, 404)
            internal = await self.client.get(
                "/internal/tasks",
                headers={
                    "X-Helpmate-Service-Token": "test-service-token",
                    "X-Helpmate-Session-Token": "runner-a",
                },
            )
            self.assertEqual(internal.status_code, 200)
            invalid_runner = await self.client.get(
                "/internal/tasks",
                headers={
                    "X-Helpmate-Service-Token": "test-service-token",
                    "X-Helpmate-Session-Token": "invalid-runner",
                },
            )
            self.assertEqual(invalid_runner.status_code, 401)

            revoke = await self.client.post(
                "/api/voice/session/revoke",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"session_token": session_token},
            )
            self.assertEqual(revoke.status_code, 200)
            revoked = await self.client.get(
                "/internal/tasks",
                headers={
                    "X-Helpmate-Service-Token": "test-service-token",
                    "X-Helpmate-Session-Token": "runner-a",
                },
            )
            self.assertEqual(revoked.status_code, 401)

    async def test_recovery_expiration_single_use_and_session_revocation(self) -> None:
        status, registration = await self.register("Recovery User", "recovery@example.com")
        self.assertEqual(status, 201)
        user_id = registration.json()["user"]["id"]
        from src.voice_agent.auth import (
            confirm_recovery_token,
            issue_recovery_token,
            _token_hash,
        )
        db = get_session_factory()()
        try:
            login_before_recovery = await self.client.post(
                "/api/auth/login",
                json={"email": "recovery@example.com", "password": "ValidPassword123"},
            )
            self.assertEqual(login_before_recovery.status_code, 200)
            old_access = login_before_recovery.json()["access_token"]
            voice_response = await self.client.post(
                "/api/voice/session",
                headers={"Authorization": f"Bearer {old_access}"},
            )
            self.assertEqual(voice_response.status_code, 200)
            old_voice_session = voice_response.json()["session_token"]

            recovery = issue_recovery_token(db, "recovery@example.com")
            self.assertIsNotNone(recovery)
            confirm_recovery_token(db, recovery, "RecoveryPassword123")
            reused_recovery = False
            try:
                confirm_recovery_token(db, recovery, "RecoveryPassword456")
            except HTTPException:
                reused_recovery = True
            self.assertTrue(reused_recovery)

            expired_recovery = issue_recovery_token(db, "recovery@example.com")
            row = db.scalar(
                select(AccountRecoveryToken).where(
                    AccountRecoveryToken.token_hash == _token_hash(expired_recovery)
                )
            )
            row.expires_at = row.expires_at - timedelta(days=3650)
            db.commit()
            expired_recovery_rejected = False
            try:
                confirm_recovery_token(db, expired_recovery, "ExpiredRecovery123")
            except HTTPException:
                expired_recovery_rejected = True
            self.assertTrue(expired_recovery_rejected)
        finally:
            db.close()

            old_access_result = await self.client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {old_access}"},
            )
            self.assertEqual(old_access_result.status_code, 401)
            old_voice = await self.client.get(
                "/internal/voice/session/verify",
                headers={
                    "X-Helpmate-Service-Token": "test-service-token",
                    "X-Helpmate-Session-Token": old_voice_session,
                },
            )
            self.assertEqual(old_voice.status_code, 401)
            new_login = await self.client.post(
                "/api/auth/login",
                json={"email": "recovery@example.com", "password": "RecoveryPassword123"},
            )
            self.assertEqual(new_login.status_code, 200)
            old_password = await self.client.post(
                "/api/auth/login",
                json={"email": "recovery@example.com", "password": "ValidPassword123"},
            )
            self.assertEqual(old_password.status_code, 401)

            recovery_response = await self.client.post(
                "/api/auth/recovery/request",
                json={"email": "unknown@example.com"},
            )
            self.assertEqual(recovery_response.status_code, 200)
            self.assertEqual(recovery_response.json(), {"accepted": True})

    async def test_registration_without_verification_and_recovery_email_workflow(self) -> None:
        registration = await self.client.post(
            "/api/auth/register",
            json={
                "name": "Workflow User",
                "email": "workflow@example.com",
                "password": "ValidPassword123",
                "timezone_name": "America/New_York",
            },
        )
        self.assertEqual(registration.status_code, 201)
        self.assertNotIn("verification_required", registration.json())
        self.assertEqual(
            (
                await self.client.post(
                    "/api/auth/login",
                    json={"email": "workflow@example.com", "password": "ValidPassword123"},
                )
            ).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/auth/verify/request", json={"email": "workflow@example.com"}
                )
            ).status_code,
            404,
        )

        login = await self.client.post(
            "/api/auth/login",
            json={"email": "workflow@example.com", "password": "ValidPassword123"},
        )
        self.assertEqual(login.status_code, 200)
        old_access = login.json()["access_token"]
        voice = await self.client.post(
            "/api/voice/session", headers={"Authorization": f"Bearer {old_access}"}
        )
        self.assertEqual(voice.status_code, 200)
        voice_token = voice.json()["session_token"]

        with (
            patch.object(api, "email_is_configured", return_value=True),
            patch.object(api, "send_recovery_email") as send_recovery,
        ):
            known = await self.client.post(
                "/api/auth/recovery/request", json={"email": "workflow@example.com"}
            )
            unknown = await self.client.post(
                "/api/auth/recovery/request", json={"email": "missing@example.com"}
            )
            self.assertEqual(known.json(), unknown.json())
            recovery_token = send_recovery.call_args.args[2]

        reset = await self.client.post(
            "/api/auth/recovery/confirm",
            json={"token": recovery_token, "new_password": "UpdatedPassword456"},
        )
        self.assertEqual(reset.status_code, 200)
        self.assertEqual(
            (
                await self.client.get(
                    "/api/auth/me", headers={"Authorization": f"Bearer {old_access}"}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.client.get(
                    "/internal/voice/session/verify",
                    headers={
                        "X-Helpmate-Service-Token": "test-service-token",
                        "X-Helpmate-Session-Token": voice_token,
                    },
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/auth/login",
                    json={"email": "workflow@example.com", "password": "UpdatedPassword456"},
                )
            ).status_code,
            200,
        )

    async def test_login_register_and_refresh_rate_limits(self) -> None:
        api._rate_limiter.reset()
        with patch.dict(
            os.environ,
            {
                "HELPMATE_LOGIN_RATE_LIMIT": "1",
                "HELPMATE_REGISTER_RATE_LIMIT": "1",
                "HELPMATE_REFRESH_RATE_LIMIT": "1",
            },
        ):
            login_first = await self.client.post(
                "/api/auth/login",
                json={"email": "none@example.com", "password": "WrongPassword123"},
            )
            login_second = await self.client.post(
                "/api/auth/login",
                json={"email": "none@example.com", "password": "WrongPassword123"},
            )
            self.assertEqual(login_first.status_code, 401)
            self.assertEqual(login_second.status_code, 429)

            register_first = await self.register("Limit A", "limit-a@example.com")
            register_second = await self.register("Limit B", "limit-b@example.com")
            self.assertEqual(register_first[0], 201, register_first[1].text)
            self.assertEqual(register_second[0], 429)

            api._rate_limiter.reset()
            refresh = await self.register_and_login("Limit C", "limit-c@example.com")
            csrf = refresh[1].cookies["helpmate_csrf"]
            cookie = refresh[1].cookies["helpmate_refresh"]
            first_refresh = await self.client.post(
                "/api/auth/refresh",
                cookies={
                    "helpmate_refresh": cookie,
                    "helpmate_csrf": csrf,
                },
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(first_refresh.status_code, 200)
            second_refresh = await self.client.post(
                "/api/auth/refresh",
                cookies={
                    "helpmate_refresh": first_refresh.cookies["helpmate_refresh"],
                    "helpmate_csrf": first_refresh.cookies["helpmate_csrf"],
                },
                headers={"X-CSRF-Token": first_refresh.cookies["helpmate_csrf"]},
            )
            self.assertEqual(second_refresh.status_code, 429)

    async def test_recovery_endpoints_are_rate_limited(self) -> None:
        api._rate_limiter.reset()
        with patch.dict(
            os.environ,
            {
                "HELPMATE_RECOVERY_REQUEST_RATE_LIMIT": "1",
                "HELPMATE_RECOVERY_CONFIRM_RATE_LIMIT": "1",
            },
        ):
            recovery_request = {"email": "unknown-rate@example.com"}
            self.assertEqual(
                (await self.client.post("/api/auth/recovery/request", json=recovery_request)).status_code,
                200,
            )
            self.assertEqual(
                (await self.client.post("/api/auth/recovery/request", json=recovery_request)).status_code,
                429,
            )

            recovery_confirm = {
                "token": "invalid-token",
                "new_password": "ValidPassword123",
            }
            self.assertEqual(
                (await self.client.post("/api/auth/recovery/confirm", json=recovery_confirm)).status_code,
                400,
            )
            self.assertEqual(
                (await self.client.post("/api/auth/recovery/confirm", json=recovery_confirm)).status_code,
                429,
            )

    async def test_task_reminder_note_history_and_history_isolation(self) -> None:
        _, response_a = await self.register_and_login("User A", "a@example.com")
        _, response_b = await self.register_and_login("User B", "b@example.com")
        token_a = response_a.json()["access_token"]
        token_b = response_b.json()["access_token"]
        user_a = response_a.json()["user"]["id"]
        user_b = response_b.json()["user"]["id"]
        self.assertNotEqual(user_a, user_b)

        task_a = await self.client.post(
            "/api/tasks",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"title": "Private task", "due_date": None},
        )
        self.assertEqual(task_a.status_code, 201)
        task_id = task_a.json()["id"]

        list_b = await self.client.get(
            "/api/tasks?status=all",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(list_b.status_code, 200)
        self.assertEqual(list_b.json(), [])

        update_b = await self.client.patch(
            f"/api/tasks/{task_id}",
            headers={"Authorization": f"Bearer {token_b}"},
            json={"title": "Stolen update"},
        )
        self.assertEqual(update_b.status_code, 404)

        delete_b = await self.client.delete(
            f"/api/tasks/{task_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(delete_b.status_code, 404)

        reminder_a = await self.client.post(
            "/api/reminders",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"title": "Private reminder", "remind_at": "2027-01-01T10:00"},
        )
        self.assertEqual(reminder_a.status_code, 201)
        reminder_id = reminder_a.json()["id"]
        reminder_b = await self.client.get(
            "/api/reminders?status=all",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(reminder_b.json(), [])
        reminder_delete_b = await self.client.delete(
            f"/api/reminders/{reminder_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(reminder_delete_b.status_code, 404)

        note_a = await self.client.post(
            "/api/notes",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"title": "Private note", "content": "Only user A"},
        )
        self.assertEqual(note_a.status_code, 201)
        note_id = note_a.json()["id"]
        note_b = await self.client.get(
            "/api/notes",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(note_b.json(), [])
        note_update_b = await self.client.patch(
            f"/api/notes/{note_id}",
            headers={"Authorization": f"Bearer {token_b}"},
            json={"title": "Changed", "content": "Cross-user write"},
        )
        self.assertEqual(note_update_b.status_code, 404)

        history_a = await self.client.get(
            "/api/history",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        history_b = await self.client.get(
            "/api/history",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertGreaterEqual(len(history_a.json()), 3)
        self.assertEqual(history_b.json(), [])

    async def test_internal_requires_service_and_voice_session(self) -> None:
        _, response_a = await self.register_and_login("Voice User", "voice@example.com")
        access_token = response_a.json()["access_token"]

        session = await self.client.post(
            "/api/voice/session",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(session.status_code, 200)
        session_token = session.json()["session_token"]

        without_session = await self.client.get(
            "/internal/tasks",
            headers={"X-Helpmate-Service-Token": "test-service-token"},
        )
        self.assertEqual(without_session.status_code, 401)

        with_wrong_service = await self.client.get(
            "/internal/tasks",
            headers={
                "X-Helpmate-Service-Token": "wrong-service-token",
                "X-Helpmate-Session-Token": session_token,
            },
        )
        self.assertEqual(with_wrong_service.status_code, 401)

        verified = await self.client.get(
            "/internal/voice/session/verify",
            headers={
                "X-Helpmate-Service-Token": "test-service-token",
                "X-Helpmate-Session-Token": session_token,
            },
        )
        self.assertEqual(verified.status_code, 200)
        self.assertTrue(verified.json()["verified"])

        created = await self.client.post(
            "/internal/tasks",
            headers={
                "X-Helpmate-Service-Token": "test-service-token",
                "X-Helpmate-Session-Token": session_token,
            },
            json={"title": "Voice task", "due_date": None},
        )
        self.assertEqual(created.status_code, 201)

    async def test_public_personal_routes_require_access_token(self) -> None:
        task = await self.client.get("/api/tasks")
        reminder = await self.client.get("/api/reminders")
        note = await self.client.get("/api/notes")
        history = await self.client.get("/api/history")
        me = await self.client.get("/api/auth/me")
        self.assertEqual(task.status_code, 401)
        self.assertEqual(reminder.status_code, 401)
        self.assertEqual(note.status_code, 401)
        self.assertEqual(history.status_code, 401)
        self.assertEqual(me.status_code, 401)


if __name__ == "__main__":
    unittest.main()
