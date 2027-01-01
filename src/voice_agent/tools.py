"""Personal task, reminder, note, and knowledge tools for HelpMate AI."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Sequence
from types import TracebackType
from typing import Any

import httpx
from pipecat.processors.aggregators.llm_context import LLMContext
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
use its start time. The user's IANA timezone is {current_timezone}. Confirm the
scheduled date and time in that timezone in understandable language. If the
timezone is unknown, ask the user to set it before scheduling a reminder. Do not
ask for an explicit date when the relative date is clear.
""".strip()


class HelpMateApiError(Exception):
    """A safe, user-facing error from the FastAPI service."""

    def __init__(self, message: str, *, category: str = "api_error") -> None:
        super().__init__(message)
        self.category = category


_API_TIMEOUT = httpx.Timeout(connect=3.0, read=12.0, write=8.0, pool=3.0)
_VOICE_SESSION_BIND_WAIT_SECONDS = 10.0
_VOICE_SESSION_BIND_RETRY_SECONDS = 0.2


def _create_api_client(
    session_token: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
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
            transport=transport,
        )
    except (ValueError, httpx.InvalidURL) as exc:
        raise HelpMateApiError("HELPMATE_API_BASE_URL is invalid.") from exc


class HelpMateApiSession:
    """Own the authenticated HTTP client for one Pipecat bot session."""

    def __init__(
        self,
        session_token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        normalized_token = session_token.strip()
        if not normalized_token:
            raise HelpMateApiError("A valid authenticated voice session is required.")
        self._client = _create_api_client(normalized_token, transport=transport)

    @property
    def is_closed(self) -> bool:
        return self._client.is_closed

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        query_params: dict[str, str] | None = None,
    ) -> httpx.Response:
        if self._client.is_closed:
            raise HelpMateApiError("This HelpMate voice session is closed.")
        return await self._client.request(
            method,
            path,
            json=json,
            params=query_params,
        )

    async def aclose(self) -> None:
        if not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> HelpMateApiSession:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        del _exc_type, _exc_value, _traceback
        await self.aclose()


ToolHandler = Callable[..., Awaitable[Any]]


class HelpMateSessionContext(LLMContext):
    """Attach one authenticated API session to its owning Pipecat context."""

    def __init__(
        self,
        api_session: HelpMateApiSession,
        tools: Sequence[ToolHandler],
    ) -> None:
        super().__init__(tools=list(tools))
        self.api_session = api_session


def _api_session_from_params(params: FunctionCallParams) -> HelpMateApiSession:
    context = params.context
    if not isinstance(context, HelpMateSessionContext):
        raise HelpMateApiError("HelpMate voice-session context is unavailable.")
    return context.api_session


async def _request_api(
    api_session: HelpMateApiSession,
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    query_params: dict[str, str] | None = None,
) -> Any:
    try:
        response = await api_session.request(
            method,
            path,
            json=json,
            query_params=query_params,
        )
    except httpx.TimeoutException as exc:
        raise HelpMateApiError(
            "FastAPI request timed out. Please try again.", category="fastapi_timeout"
        ) from exc
    except httpx.ConnectError as exc:
        raise HelpMateApiError(
            "FastAPI is unavailable because a connection could not be established. "
            "Check HELPMATE_API_BASE_URL and confirm "
            "the API server is running.",
            category="fastapi_connect_error",
        ) from exc
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise HelpMateApiError(
            "FastAPI is unavailable. Please try again later.",
            category="fastapi_request_error",
        ) from exc

    if not response.is_success:
        detail = None
        try:
            payload = response.json()
            detail = payload.get("detail") if isinstance(payload, dict) else None
        except ValueError:
            pass

        if detail == "Invalid internal service credentials.":
            message = "FastAPI rejected internal service authentication."
            category = "service_auth_rejected"
        elif detail == "Internal service authentication is not configured.":
            message = "FastAPI internal service authentication is not configured."
            category = "service_auth_not_configured"
        elif detail == "Voice session credentials have expired.":
            message = "The HelpMate voice session has expired. Start a new session."
            category = "voice_session_expired"
        elif detail == "Valid voice session credentials are required.":
            message = "FastAPI has not accepted this voice session yet."
            category = "voice_session_not_ready"
        elif response.status_code in {401, 403}:
            message = "FastAPI rejected internal authentication."
            category = "internal_auth_rejected"
        elif response.status_code == 404:
            message = "The requested record was not found."
            category = "not_found"
        elif response.status_code in {400, 422}:
            message = f"FastAPI rejected the requested data (HTTP {response.status_code})."
            category = "request_rejected"
        else:
            message = f"FastAPI could not complete the request (HTTP {response.status_code})."
            category = "api_http_error"
        raise HelpMateApiError(message, category=category)

    try:
        return response.json()
    except ValueError as exc:
        raise HelpMateApiError(
            "FastAPI returned an invalid response.", category="invalid_api_response"
        ) from exc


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
        return await _request_api(
            _api_session_from_params(params),
            method,
            path,
            json=json,
            query_params=query_params,
        )
    except HelpMateApiError as exc:
        await params.result_callback(
            {**failure_result, "success": False, "error": str(exc)}
        )
        return None


async def verify_voice_session(
    api_session: HelpMateApiSession,
) -> dict[str, Any]:
    """Verify session binding, tolerating Pipecat /start-to-bind scheduling."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _VOICE_SESSION_BIND_WAIT_SECONDS
    while True:
        try:
            return await _request_api(
                api_session, "GET", "/internal/voice/session/verify"
            )
        except HelpMateApiError as exc:
            if exc.category != "voice_session_not_ready" or loop.time() >= deadline:
                raise
            await asyncio.sleep(_VOICE_SESSION_BIND_RETRY_SECONDS)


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
