from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import api
from src.voice_agent import tools


class ToolParams:
    def __init__(self, context: tools.HelpMateSessionContext) -> None:
        self.context = context
        self.result: object | None = None

    async def result_callback(self, result: object) -> None:
        self.result = result


class InternalApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        api._rate_limiter.reset()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.environment = patch.dict(
            os.environ,
            {
                "HELPMATE_DB_PATH": str(Path(self.temp_dir.name) / "test.db"),
                "HELPMATE_SERVICE_TOKEN": "test-service-token",
                "HELPMATE_JWT_SECRET": "test-only-jwt-secret-long-enough",
                "HELPMATE_API_BASE_URL": "http://127.0.0.1:8000",
            },
        )
        self.environment.start()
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
            },
        )
        self.assertEqual(register_response.status_code, 201)
        access_token = register_response.json()["access_token"]
        session_response = await self.client.post(
            "/api/voice/session",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(session_response.status_code, 200)
        self.session_token = session_response.json()["session_token"]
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
        self.environment.stop()
        self.temp_dir.cleanup()

    async def test_internal_routes_require_service_token(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
        ) as unauthenticated_client:
            response = await unauthenticated_client.get("/internal/tasks")

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("test-service-token", response.text)

    async def test_service_token_is_not_sent_over_remote_http(self) -> None:
        with patch.dict(
            os.environ,
            {"HELPMATE_API_BASE_URL": "http://api.example.test"},
        ):
            with self.assertRaisesRegex(tools.HelpMateApiError, "must use HTTPS"):
                tools.HelpMateApiSession(self.session_token)

    async def test_global_client_replacement_regression_keeps_sessions_isolated(self) -> None:
        register_b = await self.client.post(
            "/api/auth/register",
            json={
                "name": "Second User",
                "email": "second@example.com",
                "password": "ValidPassword123",
            },
        )
        self.assertEqual(register_b.status_code, 201)
        access_token_b = register_b.json()["access_token"]
        voice_b = await self.client.post(
            "/api/voice/session",
            headers={"Authorization": f"Bearer {access_token_b}"},
        )
        self.assertEqual(voice_b.status_code, 200)
        session_token_b = voice_b.json()["session_token"]

        concurrent_creates = 0
        both_creates_started = asyncio.Event()
        observed_credentials: list[tuple[str, str, str]] = []

        def make_handler(session_name: str):
            async def handle(request: httpx.Request) -> httpx.Response:
                nonlocal concurrent_creates
                credential = request.headers.get("X-Helpmate-Session-Token", "")
                observed_credentials.append(
                    (session_name, credential, request.url.path)
                )
                if request.method == "POST" and request.url.path == "/internal/tasks":
                    concurrent_creates += 1
                    if concurrent_creates == 2:
                        both_creates_started.set()
                    await asyncio.wait_for(both_creates_started.wait(), timeout=5)
                return await self.client.send(request)

            return handle

        async def open_session(session_token: str, name: str):
            await asyncio.sleep(0)
            return tools.HelpMateApiSession(
                session_token,
                transport=httpx.MockTransport(make_handler(name)),
            )

        session_a, session_b = await asyncio.gather(
            open_session(self.session_token, "A"),
            open_session(session_token_b, "B"),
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

            tasks_a = ToolParams(context_a)
            concurrent_tasks_a = ToolParams(context_a)
            tasks_b = ToolParams(context_b)
            await asyncio.gather(
                tools.list_tasks(tasks_a, status="all"),
                tools.list_tasks(concurrent_tasks_a, status="all"),
                tools.list_tasks(tasks_b, status="all"),
            )
            self.assertEqual(
                [task["title"] for task in tasks_a.result["tasks"]],
                ["User A task"],
            )
            self.assertEqual(
                [task["title"] for task in concurrent_tasks_a.result["tasks"]],
                ["User A task"],
            )
            self.assertEqual(
                [task["title"] for task in tasks_b.result["tasks"]],
                ["User B task"],
            )

            cross_update_a = ToolParams(context_a)
            cross_update_b = ToolParams(context_b)
            await asyncio.gather(
                tools.update_task(
                    cross_update_a,
                    create_b.result["id"],
                    title="Cross-user change",
                ),
                tools.update_task(
                    cross_update_b,
                    create_a.result["id"],
                    title="Cross-user change",
                ),
            )
            self.assertFalse(cross_update_a.result["updated"])
            self.assertFalse(cross_update_b.result["updated"])

            self.assertTrue(
                any(name == "A" and credential == self.session_token
                    for name, credential, _ in observed_credentials)
            )
            self.assertTrue(
                any(name == "B" and credential == session_token_b
                    for name, credential, _ in observed_credentials)
            )
            self.assertTrue(
                all(
                    credential == self.session_token
                    for name, credential, _ in observed_credentials
                    if name == "A"
                )
            )
            self.assertTrue(
                all(
                    credential == session_token_b
                    for name, credential, _ in observed_credentials
                    if name == "B"
                )
            )

            await session_b.aclose()
            self.assertTrue(session_b.is_closed)
            self.assertFalse(session_a.is_closed)

            after_b_closed = ToolParams(context_a)
            await tools.create_task(after_b_closed, "User A after B closes")
            self.assertTrue(after_b_closed.result["created"])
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
