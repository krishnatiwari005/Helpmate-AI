from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

import api
from src.voice_agent import tools
from src.voice_agent.auth import _token_hash
from src.voice_agent.database import get_session_factory, reset_database
from src.voice_agent.db_models import Task, User, VoiceSession
from tests.postgres_test_utils import create_temp_schema, drop_temp_schema


class ToolParams:
    def __init__(self, context: tools.HelpMateSessionContext) -> None:
        self.context = context
        self.result: object | None = None

    async def result_callback(self, result: object) -> None:
        self.result = result


class InternalApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        api._rate_limiter.reset()
        self.schema = create_temp_schema()
        self.environment = patch.dict(
            os.environ,
            {
                "HELPMATE_TEST_SCHEMA": self.schema,
                "HELPMATE_SERVICE_TOKEN": "test-service-token",
                "HELPMATE_JWT_SECRET": "test-only-jwt-secret-long-enough",
                "HELPMATE_API_BASE_URL": "http://127.0.0.1:8000",
            },
        )
        self.environment.start()
        reset_database()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
        )
        register_response = await self.client.post(
            "/api/auth/register",
            json={
                "name": "Test User",
                "email": "test@example.com",
                "password": "ValidPassword123",
                "timezone_name": "Asia/Kolkata",
            },
        )
        self.assertEqual(register_response.status_code, 201)
        setup_user = get_session_factory()()
        try:
            user = setup_user.scalar(select(User).where(User.email == "test@example.com"))
            assert user is not None
            user.email_verified = False
            setup_user.commit()
        finally:
            setup_user.close()
        login_response = await self.client.post(
            "/api/auth/login",
            json={"email": "test@example.com", "password": "ValidPassword123"},
        )
        self.assertEqual(login_response.status_code, 200)
        access_token = login_response.json()["access_token"]
        session_response = await self.client.post(
            "/api/voice/session",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(session_response.status_code, 200)
        self.session_token = session_response.json()["session_token"]
        setup_db = get_session_factory()()
        try:
            setup_voice_row = setup_db.scalar(
                select(VoiceSession).where(
                    VoiceSession.session_token_hash == _token_hash(self.session_token)
                )
            )
            self.assertIsNotNone(setup_voice_row)
        finally:
            setup_db.close()
        await self.client.aclose()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Helpmate-Service-Token": "test-service-token",
                "X-Helpmate-Session-Token": self.session_token,
            },
        )
        self.api_session = tools.HelpMateApiSession(
            self.session_token,
            transport=httpx.ASGITransport(app=api.app),
        )
        self.tool_context = tools.HelpMateSessionContext(
            self.api_session,
            tools.HELPMATE_TOOLS,
        )

    async def asyncTearDown(self) -> None:
        await self.api_session.aclose()
        await self.client.aclose()
        reset_database()
        self.environment.stop()
        drop_temp_schema(self.schema)

    async def test_task_and_history_roll_back_together_when_history_insert_fails(self) -> None:
        failing_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app, raise_app_exceptions=False),
            base_url="http://testserver",
            headers={"Authorization": self.client.headers["Authorization"]},
        )
        try:
            with patch.object(api, "add_history", side_effect=RuntimeError("history unavailable")):
                response = await failing_client.post(
                    "/api/tasks", json={"title": "must roll back", "due_date": None}
                )
            self.assertEqual(response.status_code, 500)
        finally:
            await failing_client.aclose()

        db = get_session_factory()()
        try:
            self.assertIsNone(
                db.scalar(select(Task).where(Task.title == "must roll back"))
            )
        finally:
            db.close()

    async def test_internal_routes_require_service_token(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
        ) as unauthenticated_client:
            response = await unauthenticated_client.get("/internal/tasks")

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("test-service-token", response.text)

    async def test_pipecat_session_verification_reaches_internal_endpoint(self) -> None:
        result = await tools.verify_voice_session(self.api_session)

        self.assertTrue(result["verified"])

    async def test_pipecat_session_verification_retries_runner_token_bind_race(self) -> None:
        request_count = 0

        async def delayed_bind(request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            if request_count == 1:
                return httpx.Response(
                    401,
                    json={"detail": "Valid voice session credentials are required."},
                    request=request,
                )
            return httpx.Response(200, json={"verified": True, "user_id": 101}, request=request)

        session = tools.HelpMateApiSession(
            "test-session-credential",
            transport=httpx.MockTransport(delayed_bind),
        )
        try:
            result = await tools.verify_voice_session(session)
            self.assertTrue(result["verified"])
            self.assertEqual(request_count, 2)
        finally:
            await session.aclose()

    async def test_service_token_rejection_is_not_retried_as_bind_race(self) -> None:
        request_count = 0

        async def rejected_service(request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            return httpx.Response(
                401,
                json={"detail": "Invalid internal service credentials."},
                request=request,
            )

        session = tools.HelpMateApiSession(
            "test-session-credential",
            transport=httpx.MockTransport(rejected_service),
        )
        try:
            with self.assertRaises(tools.HelpMateApiError) as raised:
                await tools.verify_voice_session(session)
            self.assertEqual(raised.exception.category, "service_auth_rejected")
            self.assertEqual(request_count, 1)
        finally:
            await session.aclose()

    async def test_connect_error_is_actionable_and_does_not_echo_transport_details(self) -> None:
        async def unavailable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("private-host-detail-and-token", request=request)

        session = tools.HelpMateApiSession(
            "test-session-credential",
            transport=httpx.MockTransport(unavailable),
        )
        try:
            with self.assertRaises(tools.HelpMateApiError) as raised:
                await tools.verify_voice_session(session)
            self.assertIn("Check HELPMATE_API_BASE_URL", str(raised.exception))
            self.assertIn("API server is running", str(raised.exception))
            self.assertNotIn("private-host-detail", str(raised.exception))
            self.assertNotIn("test-session-credential", str(raised.exception))
        finally:
            await session.aclose()

    async def test_service_token_is_not_sent_over_remote_http(self) -> None:
        with patch.dict(
            os.environ,
            {"HELPMATE_API_BASE_URL": "http://api.example.test"},
        ):
            with self.assertRaisesRegex(tools.HelpMateApiError, "must use HTTPS"):
                tools.HelpMateApiSession(self.session_token)

    async def test_global_client_replacement_regression_keeps_sessions_isolated(self) -> None:
        session_token_a = "mock-user-a-session"
        session_token_b = "mock-user-b-session"
        observed_credentials: list[tuple[str, str, str]] = []

        async def handler_a(request: httpx.Request) -> httpx.Response:
            observed_credentials.append(
                ("A", request.headers.get("X-Helpmate-Session-Token", ""), request.url.path)
            )
            if request.method == "POST":
                return httpx.Response(201, json={"id": 1, "title": "User A task", "status": "pending"}, request=request)
            return httpx.Response(200, json=[{"id": 1, "title": "User A task"}], request=request)

        async def handler_b(request: httpx.Request) -> httpx.Response:
            observed_credentials.append(
                ("B", request.headers.get("X-Helpmate-Session-Token", ""), request.url.path)
            )
            if request.method == "POST":
                return httpx.Response(201, json={"id": 2, "title": "User B task", "status": "pending"}, request=request)
            return httpx.Response(200, json=[{"id": 2, "title": "User B task"}], request=request)

        session_a = tools.HelpMateApiSession(
            session_token_a,
            transport=httpx.MockTransport(handler_a),
        )
        session_b = tools.HelpMateApiSession(
            session_token_b,
            transport=httpx.MockTransport(handler_b),
        )
        context_a = tools.HelpMateSessionContext(session_a, tools.HELPMATE_TOOLS)
        context_b = tools.HelpMateSessionContext(session_b, tools.HELPMATE_TOOLS)

        try:
            self.assertIsNot(session_a._client, session_b._client)
            self.assertFalse(hasattr(tools, "_api_client"))
            self.assertFalse(hasattr(tools, "_api_session_token"))
            self.assertFalse(hasattr(tools, "_active_api_sessions"))

            create_a = ToolParams(context_a)
            create_b = ToolParams(context_b)
            await asyncio.gather(
                tools.create_task(create_a, "User A task"),
                tools.create_task(create_b, "User B task"),
            )
            self.assertTrue(create_a.result["created"])
            self.assertTrue(create_b.result["created"])

            self.assertIn(
                ("A", session_token_a, "/internal/tasks"),
                observed_credentials,
            )
            self.assertIn(
                ("B", session_token_b, "/internal/tasks"),
                observed_credentials,
            )

            await session_b.aclose()
            self.assertTrue(session_b.is_closed)
            self.assertFalse(session_a.is_closed)

            after_b_closed = ToolParams(context_a)
            await tools.create_task(after_b_closed, "User A after B closes")
            self.assertTrue(
                after_b_closed.result["created"],
                after_b_closed.result,
            )
            self.assertFalse(session_a.is_closed)
        finally:
            await asyncio.gather(session_a.aclose(), session_b.aclose())

    async def test_api_session_context_closes_client_when_cancelled(self) -> None:
        session = tools.HelpMateApiSession(
            self.session_token,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={}, request=request)
            ),
        )
        entered = asyncio.Event()

        async def run_session() -> None:
            async with session:
                entered.set()
                await asyncio.Future()

        task = asyncio.create_task(run_session())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(session.is_closed)

    async def test_dashboard_and_pipecat_task_changes_share_history_once(self) -> None:
        dashboard_response = await self.client.post(
            "/api/tasks",
            json={"title": "Dashboard task", "due_date": None},
        )
        self.assertEqual(dashboard_response.status_code, 201)
        dashboard_task_id = dashboard_response.json()["id"]

        voice_params = ToolParams(self.tool_context)
        await tools.create_task(voice_params, "Voice task", "tomorrow")
        self.assertTrue(voice_params.result["created"])
        voice_task_id = voice_params.result["id"]
        self.assertNotEqual(voice_params.result["due_date"], "tomorrow")

        list_params = ToolParams(self.tool_context)
        await tools.list_tasks(list_params, status="all")
        self.assertEqual(list_params.result["count"], 2)

        update_params = ToolParams(self.tool_context)
        await tools.update_task(update_params, voice_task_id, title="Voice task updated")
        self.assertTrue(update_params.result["updated"])

        complete_params = ToolParams(self.tool_context)
        await tools.complete_task(complete_params, voice_task_id)
        self.assertTrue(complete_params.result["completed"])

        delete_params = ToolParams(self.tool_context)
        await tools.delete_task(delete_params, voice_task_id, confirmed=True)
        self.assertTrue(delete_params.result["deleted"])

        remaining = await self.client.get("/api/tasks?status=all")
        self.assertEqual([task["id"] for task in remaining.json()], [dashboard_task_id])

        history = (await self.client.get("/api/history")).json()
        task_history = [entry for entry in history if entry["kind"] == "task"]
        self.assertEqual(len(task_history), 5)
        self.assertEqual(
            sum(entry["title"] == "Created task: Voice task" for entry in task_history),
            1,
        )

    async def test_reminder_and_note_tools_use_fastapi(self) -> None:
        reminder_params = ToolParams(self.tool_context)
        await tools.create_reminder(reminder_params, "Voice reminder", "tomorrow at 15:00")
        self.assertTrue(reminder_params.result["created"])

        list_reminders_params = ToolParams(self.tool_context)
        await tools.list_reminders(list_reminders_params, status="all")
        self.assertEqual(list_reminders_params.result["count"], 1)

        reminder_id = reminder_params.result["id"]
        update_reminder_params = ToolParams(self.tool_context)
        await tools.update_reminder(
            update_reminder_params,
            reminder_id,
            title="Updated reminder",
        )
        self.assertTrue(update_reminder_params.result["updated"])

        complete_reminder_params = ToolParams(self.tool_context)
        await tools.complete_reminder(complete_reminder_params, reminder_id)
        self.assertTrue(complete_reminder_params.result["completed"])

        note_params = ToolParams(self.tool_context)
        await tools.save_note(note_params, "FastAPI is the database owner.", "Architecture")
        self.assertTrue(note_params.result["saved"])

        search_params = ToolParams(self.tool_context)
        await tools.search_notes(search_params, "database owner")
        self.assertEqual(search_params.result["count"], 1)

        note_id = note_params.result["id"]
        update_note_response = await self.client.patch(
            f"/internal/notes/{note_id}",
            json={"title": "Updated architecture", "content": "FastAPI owns application data."},
        )
        self.assertEqual(update_note_response.status_code, 200)

        delete_note_response = await self.client.delete(f"/internal/notes/{note_id}")
        self.assertEqual(delete_note_response.status_code, 200)
        self.assertTrue(delete_note_response.json()["deleted"])

        delete_reminder_params = ToolParams(self.tool_context)
        await tools.delete_reminder(
            delete_reminder_params,
            reminder_id,
            confirmed=True,
        )
        self.assertTrue(delete_reminder_params.result["deleted"])

        history = (await self.client.get("/api/history")).json()
        self.assertEqual(sum(entry["kind"] == "reminder" for entry in history), 4)
        self.assertEqual(sum(entry["kind"] == "note" for entry in history), 3)

    async def test_tool_reports_timeout_without_claiming_success(self) -> None:
        async def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("sensitive transport details", request=request)

        mock_session = tools.HelpMateApiSession(
            self.session_token,
            transport=httpx.MockTransport(timeout_handler),
        )
        mock_context = tools.HelpMateSessionContext(
            mock_session,
            tools.HELPMATE_TOOLS,
        )
        try:
            params = ToolParams(mock_context)
            await tools.create_task(params, "Must not be reported as saved")
        finally:
            await mock_session.aclose()

        self.assertFalse(params.result["created"])
        self.assertIn("timed out", params.result["error"])
        self.assertNotIn("sensitive transport details", params.result["error"])

    async def test_tool_reports_connection_failure_without_claiming_success(self) -> None:
        async def connection_error_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("sensitive connection details", request=request)

        mock_session = tools.HelpMateApiSession(
            self.session_token,
            transport=httpx.MockTransport(connection_error_handler),
        )
        mock_context = tools.HelpMateSessionContext(
            mock_session,
            tools.HELPMATE_TOOLS,
        )
        try:
            params = ToolParams(mock_context)
            await tools.create_task(params, "Must not be reported as saved")
        finally:
            await mock_session.aclose()

        self.assertFalse(params.result["created"])
        self.assertIn("unavailable", params.result["error"])
        self.assertNotIn("sensitive connection details", params.result["error"])

    async def test_tool_sanitizes_http_error_response(self) -> None:
        async def error_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                text="internal stack trace and secret",
                request=request,
            )

        mock_session = tools.HelpMateApiSession(
            self.session_token,
            transport=httpx.MockTransport(error_handler),
        )
        mock_context = tools.HelpMateSessionContext(
            mock_session,
            tools.HELPMATE_TOOLS,
        )
        try:
            params = ToolParams(mock_context)
            await tools.save_note(params, "Do not claim this was saved.")
        finally:
            await mock_session.aclose()

        self.assertFalse(params.result["saved"])
        self.assertIn("HTTP 500", params.result["error"])
        self.assertNotIn("internal stack trace", params.result["error"])
        self.assertNotIn("secret", params.result["error"])


if __name__ == "__main__":
    unittest.main()
