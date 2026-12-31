from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import api
from src.voice_agent import tools


class ToolParams:
    def __init__(self) -> None:
        self.result: object | None = None

    async def result_callback(self, result: object) -> None:
        self.result = result


class InternalApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.environment = patch.dict(
            os.environ,
            {
                "HELPMATE_DB_PATH": str(Path(self.temp_dir.name) / "test.db"),
                "HELPMATE_SERVICE_TOKEN": "test-service-token",
                "HELPMATE_JWT_SECRET": "test-only-jwt-secret-long-enough",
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
        session_token = session_response.json()["session_token"]
        await self.client.aclose()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://testserver",
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Helpmate-Service-Token": "test-service-token",
                "X-Helpmate-Session-Token": session_token,
            },
        )
        self.previous_api_client = tools._api_client
        tools._api_client = self.client

    async def asyncTearDown(self) -> None:
        tools._api_client = self.previous_api_client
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
        tools._api_client = None
        try:
            with patch.dict(
                os.environ,
                {"HELPMATE_API_BASE_URL": "http://api.example.test"},
            ):
                params = ToolParams()
                await tools.create_task(params, "Must remain unsent")
                created_client = tools._api_client
        finally:
            tools._api_client = self.client

        self.assertFalse(params.result["created"])
        self.assertIn("must use HTTPS", params.result["error"])
        self.assertIsNone(created_client)

    async def test_dashboard_and_pipecat_task_changes_share_history_once(self) -> None:
        dashboard_response = await self.client.post(
            "/api/tasks",
            json={"title": "Dashboard task", "due_date": None},
        )
        self.assertEqual(dashboard_response.status_code, 201)
        dashboard_task_id = dashboard_response.json()["id"]

        voice_params = ToolParams()
        await tools.create_task(voice_params, "Voice task", "tomorrow")
        self.assertTrue(voice_params.result["created"])
        voice_task_id = voice_params.result["id"]
        self.assertNotEqual(voice_params.result["due_date"], "tomorrow")

        list_params = ToolParams()
        await tools.list_tasks(list_params, status="all")
        self.assertEqual(list_params.result["count"], 2)

        update_params = ToolParams()
        await tools.update_task(update_params, voice_task_id, title="Voice task updated")
        self.assertTrue(update_params.result["updated"])

        complete_params = ToolParams()
        await tools.complete_task(complete_params, voice_task_id)
        self.assertTrue(complete_params.result["completed"])

        delete_params = ToolParams()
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
        reminder_params = ToolParams()
        await tools.create_reminder(reminder_params, "Voice reminder", "tomorrow at 15:00")
        self.assertTrue(reminder_params.result["created"])

        list_reminders_params = ToolParams()
        await tools.list_reminders(list_reminders_params, status="all")
        self.assertEqual(list_reminders_params.result["count"], 1)

        reminder_id = reminder_params.result["id"]
        update_reminder_params = ToolParams()
        await tools.update_reminder(
            update_reminder_params,
            reminder_id,
            title="Updated reminder",
        )
        self.assertTrue(update_reminder_params.result["updated"])

        complete_reminder_params = ToolParams()
        await tools.complete_reminder(complete_reminder_params, reminder_id)
        self.assertTrue(complete_reminder_params.result["completed"])

        note_params = ToolParams()
        await tools.save_note(note_params, "FastAPI is the database owner.", "Architecture")
        self.assertTrue(note_params.result["saved"])

        search_params = ToolParams()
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

        delete_reminder_params = ToolParams()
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

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(timeout_handler),
            base_url="http://testserver",
        )
        tools._api_client = mock_client
        try:
            params = ToolParams()
            await tools.create_task(params, "Must not be reported as saved")
        finally:
            tools._api_client = self.client
            await mock_client.aclose()

        self.assertFalse(params.result["created"])
        self.assertIn("timed out", params.result["error"])
        self.assertNotIn("sensitive transport details", params.result["error"])

    async def test_tool_reports_connection_failure_without_claiming_success(self) -> None:
        async def connection_error_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("sensitive connection details", request=request)

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(connection_error_handler),
            base_url="http://testserver",
        )
        tools._api_client = mock_client
        try:
            params = ToolParams()
            await tools.create_task(params, "Must not be reported as saved")
        finally:
            tools._api_client = self.client
            await mock_client.aclose()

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

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(error_handler),
            base_url="http://testserver",
        )
        tools._api_client = mock_client
        try:
            params = ToolParams()
            await tools.save_note(params, "Do not claim this was saved.")
        finally:
            tools._api_client = self.client
            await mock_client.aclose()

        self.assertFalse(params.result["saved"])
        self.assertIn("HTTP 500", params.result["error"])
        self.assertNotIn("internal stack trace", params.result["error"])
        self.assertNotIn("secret", params.result["error"])


if __name__ == "__main__":
    unittest.main()
