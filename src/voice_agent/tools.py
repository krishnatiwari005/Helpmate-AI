"""Personal task, reminder, note, and knowledge tools for HelpMate AI."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pipecat.services.llm_service import FunctionCallParams

from .knowledge_base import search_knowledge_base

HELPMATE_SYSTEM_PROMPT = """
# Personality

You are HelpMate AI, a friendly, calm, and practical everyday assistant.

Help users manage tasks, reminders, and personal notes, answer simple questions,
and explain unfamiliar topics clearly. Speak in short, natural sentences and avoid
unnecessary detail. If more detail would help, offer it.

# Capabilities

- Create, list, update, complete, and delete tasks.
- Create, list, update, complete, and delete reminders.
- Save, search, update, and delete personal notes.
- Search the local HelpMate knowledge base.

# Rules

- Ask a concise follow-up question when required details are missing.
- Never invent records, dates, or saved information.
- Before deleting or permanently changing important data, repeat the action and ask
  for explicit confirmation.
- For general knowledge, use short and understandable explanations.
- Use injected Moss context or the knowledge-base search tool for HelpMate-specific
  information. Say honestly when something is not verified.
- Report task, reminder, or note changes as successful only when the FastAPI tool
  response confirms success.
- Keep voice responses to one or two short sentences unless the user asks for detail.
- Protect the user's privacy and do not ask for sensitive information unnecessarily.

# Tools

Use search_helpmate_knowledge_base for information in the local knowledge base.
Use create_task, list_tasks, update_task, complete_task, and delete_task for tasks.
Use create_reminder, list_reminders, update_reminder, complete_reminder, and
delete_reminder for reminders.
Use save_note, search_notes, update_note, and delete_note for notes.

For explicit calendar dates, use ISO 8601 format (YYYY-MM-DD). Reminder times should
use 24-hour HH:MM format. Do not silently substitute a missing date or time.
The current local date is {current_date}. When the user says today, tomorrow, or
the day after tomorrow, preserve that phrase in the task due_date or reminder
remind_at field so FastAPI can resolve it using its local date. For reminders,
include the time in remind_at as "<relative date> at HH:MM". For a time range,
use its start time. Do not ask for an explicit date when the relative date is clear.
""".strip()


class HelpMateApiError(Exception):
    """A safe, user-facing error from the FastAPI service."""


_API_TIMEOUT = httpx.Timeout(connect=3.0, read=12.0, write=8.0, pool=3.0)
_api_client: httpx.AsyncClient | None = None
_active_api_sessions = 0
_api_session_token: str | None = None


def _create_api_client(session_token: str | None = None) -> httpx.AsyncClient:
    token = os.getenv("HELPMATE_SERVICE_TOKEN", "").strip()
    if not token:
        raise HelpMateApiError("FastAPI service authentication is not configured.")
    session_token = (session_token or "").strip()

    base_url = os.getenv("HELPMATE_API_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    if not base_url:
        raise HelpMateApiError("HELPMATE_API_BASE_URL must not be empty.")
    try:
        parsed_base_url = httpx.URL(base_url)
        if parsed_base_url.scheme != "https" and parsed_base_url.host not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise HelpMateApiError(
                "HELPMATE_API_BASE_URL must use HTTPS outside local development."
            )
        if not session_token:
            raise HelpMateApiError("A valid authenticated voice session is required.")
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Helpmate-Service-Token": token,
            "X-Helpmate-Session-Token": session_token,
            "Accept": "application/json",
        }
        return httpx.AsyncClient(
            base_url=parsed_base_url,
            headers=headers,
            timeout=_API_TIMEOUT,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            follow_redirects=False,
        )
    except (ValueError, httpx.InvalidURL) as exc:
        raise HelpMateApiError("HELPMATE_API_BASE_URL is invalid.") from exc


def _get_api_client(session_token: str | None = None) -> httpx.AsyncClient:
    global _api_client
    if _api_client is None or _api_client.is_closed:
        _api_client = _create_api_client(session_token)
    return _api_client


async def acquire_api_client(session_token: str | None = None) -> None:
    """Keep the reusable client alive while one or more bot sessions are active."""
    global _active_api_sessions, _api_client, _api_session_token
    new_session_token = (session_token or "").strip() or None
    if (
        _api_client is not None
        and not _api_client.is_closed
        and _api_session_token != new_session_token
    ):
        await _api_client.aclose()
        _api_client = None
    _api_session_token = new_session_token
    _get_api_client(new_session_token)
    _active_api_sessions += 1


async def release_api_client() -> None:
    """Close the shared HTTP client after the last bot session has ended."""
    global _active_api_sessions, _api_client, _api_session_token
    if _active_api_sessions == 0:
        return
    _active_api_sessions -= 1
    if _active_api_sessions == 0 and _api_client is not None:
        client = _api_client
        _api_client = None
        _api_session_token = None
        await client.aclose()


async def _request_api(
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    query_params: dict[str, str] | None = None,
) -> Any:
    try:
        response = await _get_api_client().request(
            method,
            path,
            json=json,
            params=query_params,
        )
    except httpx.TimeoutException as exc:
        raise HelpMateApiError("FastAPI request timed out. Please try again.") from exc
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise HelpMateApiError("FastAPI is unavailable. Please try again later.") from exc

    if not response.is_success:
        if response.status_code in {401, 403}:
            message = "FastAPI rejected internal service authentication."
        elif response.status_code == 404:
            message = "The requested record was not found."
        elif response.status_code in {400, 422}:
            message = f"FastAPI rejected the requested data (HTTP {response.status_code})."
        else:
            message = f"FastAPI could not complete the request (HTTP {response.status_code})."
        raise HelpMateApiError(message)

    try:
        return response.json()
    except ValueError as exc:
        raise HelpMateApiError("FastAPI returned an invalid response.") from exc


async def _call_api_tool(
    params: FunctionCallParams,
    method: str,
    path: str,
    *,
    failure_result: dict[str, Any],
    json: dict[str, Any] | None = None,
    query_params: dict[str, str] | None = None,
) -> Any | None:
    try:
        return await _request_api(method, path, json=json, query_params=query_params)
    except HelpMateApiError as exc:
        await params.result_callback(
            {**failure_result, "success": False, "error": str(exc)}
        )
        return None


async def verify_voice_session() -> dict[str, Any]:
    """Verify that the Pipecat session is bound to an authenticated local user."""
    return await _request_api("GET", "/internal/voice/session/verify")


async def search_helpmate_knowledge_base(params: FunctionCallParams, query: str):
    await params.result_callback(search_knowledge_base(query))


async def create_task(params: FunctionCallParams, title: str, due_date: str | None = None):
    result = await _call_api_tool(
        params,
        "POST",
        "/internal/tasks",
        json={"title": title, "due_date": due_date},
        failure_result={"created": False},
    )
    if result is not None:
        await params.result_callback({"created": True, **result})


async def list_tasks(params: FunctionCallParams, status: str = "pending", due_date: str | None = None):
    query_params = {"status": status}
    if due_date:
        query_params["due_date"] = due_date
    result = await _call_api_tool(
        params,
        "GET",
        "/internal/tasks",
        query_params=query_params,
        failure_result={},
    )
    if result is not None:
        await params.result_callback({"tasks": result, "count": len(result)})


async def update_task(params: FunctionCallParams, task_id: int, title: str | None = None, due_date: str | None = None):
    payload: dict[str, Any] = {}
    if title is not None:
        payload["title"] = title
    if due_date is not None:
        payload["due_date"] = due_date
    result = await _call_api_tool(
        params,
        "PATCH",
        f"/internal/tasks/{task_id}",
        json=payload,
        failure_result={"updated": False, "id": task_id},
    )
    if result is not None:
        await params.result_callback({"updated": True, **result})


async def complete_task(params: FunctionCallParams, task_id: int):
    result = await _call_api_tool(
        params,
        "POST",
        f"/internal/tasks/{task_id}/complete",
        failure_result={"completed": False, "id": task_id},
    )
    if result is not None:
        await params.result_callback({"completed": True, **result})


async def delete_task(params: FunctionCallParams, task_id: int, confirmed: bool = False):
    if not confirmed:
        await params.result_callback({"deleted": False, "confirmation_required": True, "id": task_id})
        return
    result = await _call_api_tool(
        params,
        "DELETE",
        f"/internal/tasks/{task_id}",
        failure_result={"deleted": False, "id": task_id},
    )
    if result is not None:
        await params.result_callback({"deleted": True, "id": task_id})


async def create_reminder(params: FunctionCallParams, title: str, remind_at: str):
    result = await _call_api_tool(
        params,
        "POST",
        "/internal/reminders",
        json={"title": title, "remind_at": remind_at},
        failure_result={"created": False},
    )
    if result is not None:
        await params.result_callback({"created": True, **result})


async def list_reminders(params: FunctionCallParams, status: str = "pending"):
    result = await _call_api_tool(
        params,
        "GET",
        "/internal/reminders",
        query_params={"status": status},
        failure_result={},
    )
    if result is not None:
        await params.result_callback({"reminders": result, "count": len(result)})


async def update_reminder(
    params: FunctionCallParams,
    reminder_id: int,
    title: str | None = None,
    remind_at: str | None = None,
):
    payload: dict[str, Any] = {}
    if title is not None:
        payload["title"] = title
    if remind_at is not None:
        payload["remind_at"] = remind_at
    result = await _call_api_tool(
        params,
        "PATCH",
        f"/internal/reminders/{reminder_id}",
        json=payload,
        failure_result={"updated": False, "id": reminder_id},
    )
    if result is not None:
        await params.result_callback({"updated": True, **result})


async def complete_reminder(params: FunctionCallParams, reminder_id: int):
    result = await _call_api_tool(
        params,
        "POST",
        f"/internal/reminders/{reminder_id}/complete",
        failure_result={"completed": False, "id": reminder_id},
    )
    if result is not None:
        await params.result_callback({"completed": True, **result})


async def delete_reminder(
    params: FunctionCallParams,
    reminder_id: int,
    confirmed: bool = False,
):
    if not confirmed:
        await params.result_callback(
            {"deleted": False, "confirmation_required": True, "id": reminder_id}
        )
        return
    result = await _call_api_tool(
        params,
        "DELETE",
        f"/internal/reminders/{reminder_id}",
        failure_result={"deleted": False, "id": reminder_id},
    )
    if result is not None:
        await params.result_callback({"deleted": True, "id": reminder_id})


async def save_note(params: FunctionCallParams, content: str, title: str | None = None):
    result = await _call_api_tool(
        params,
        "POST",
        "/internal/notes",
        json={"content": content, "title": title},
        failure_result={"saved": False},
    )
    if result is not None:
        await params.result_callback({"saved": True, **result})


async def search_notes(params: FunctionCallParams, query: str = ""):
    result = await _call_api_tool(
        params,
        "GET",
        "/internal/notes",
        query_params={"q": query},
        failure_result={},
    )
    if result is not None:
        await params.result_callback({"notes": result, "count": len(result)})


async def update_note(
    params: FunctionCallParams,
    note_id: int,
    content: str,
    title: str | None = None,
):
    payload: dict[str, Any] = {"content": content}
    if title is not None:
        payload["title"] = title
    result = await _call_api_tool(
        params,
        "PATCH",
        f"/internal/notes/{note_id}",
        json=payload,
        failure_result={"updated": False, "id": note_id},
    )
    if result is not None:
        await params.result_callback({"updated": True, **result})


async def delete_note(
    params: FunctionCallParams,
    note_id: int,
    confirmed: bool = False,
):
    if not confirmed:
        await params.result_callback(
            {"deleted": False, "confirmation_required": True, "id": note_id}
        )
        return
    result = await _call_api_tool(
        params,
        "DELETE",
        f"/internal/notes/{note_id}",
        failure_result={"deleted": False, "id": note_id},
    )
    if result is not None:
        await params.result_callback({"deleted": True, "id": note_id})


HELPMATE_TOOLS = [
    search_helpmate_knowledge_base,
    create_task,
    list_tasks,
    update_task,
    complete_task,
    delete_task,
    create_reminder,
    list_reminders,
    update_reminder,
    complete_reminder,
    delete_reminder,
    save_note,
    search_notes,
    update_note,
    delete_note,
]
