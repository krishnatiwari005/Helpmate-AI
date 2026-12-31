"""FastAPI application for HelpMate dashboard, authentication, and internal tools."""

from __future__ import annotations

import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Literal

import jwt
from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from openai import AsyncOpenAI
from pydantic import BaseModel

from src.voice_agent.auth import (
    AuthResult,
    LoginInput,
    REFRESH_COOKIE_NAME,
    RegisterInput,
    RecoveryConfirmInput,
    RecoveryRequestInput,
    VerificationConfirmInput,
    VerificationRequestInput,
    VoiceSessionResult,
    VoiceSessionBindInput,
    VoiceSessionRevokeInput,
    CurrentUser,
    bind_voice_runner_token,
    confirm_recovery_token,
    confirm_verification_token,
    issue_voice_session,
    issue_recovery_token,
    issue_verification_token,
    login_user,
    register_user,
    revoke_all_refresh_tokens,
    revoke_refresh_token,
    revoke_voice_session,
    rotate_refresh_token,
    verify_voice_session,
    verify_voice_runner_token,
)
from src.voice_agent.config import load_local_environment
from src.voice_agent.database import _connect
from src.voice_agent.history import add_history, list_history
from src.voice_agent.knowledge_base import search_knowledge_base

load_local_environment()


def _configured_origins() -> list[str]:
    configured = os.getenv("HELPMATE_FRONTEND_ORIGINS", "").strip()
    if configured:
        return [origin.strip().rstrip("/") for origin in configured.split(",") if origin.strip()]
    if os.getenv("RENDER") or os.getenv("VERCEL"):
        return []
    return ["http://localhost:5173", "http://127.0.0.1:5173"]


app = FastAPI(title="HelpMate AI", version="2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_configured_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class TaskInput(BaseModel):
    title: str
    due_date: str | None = None


class TaskUpdateInput(BaseModel):
    title: str | None = None
    due_date: str | None = None


class ReminderInput(BaseModel):
    title: str
    remind_at: str


class ReminderUpdateInput(BaseModel):
    title: str | None = None
    remind_at: str | None = None


class NoteInput(BaseModel):
    title: str | None = None
    content: str


class ChatInput(BaseModel):
    message: str


def _normalize_due_date(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    normalized = value.strip().casefold()
    relative_days = {
        "today": 0,
        "tomorrow": 1,
        "day after tomorrow": 2,
        "the day after tomorrow": 2,
    }
    if normalized in relative_days:
        target = datetime.now().astimezone().date() + timedelta(days=relative_days[normalized])
        return target.isoformat()
    try:
        return datetime.strptime(normalized, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise HTTPException(400, "due_date must use YYYY-MM-DD or a supported relative date.") from exc


def _normalize_reminder_datetime(value: str) -> str:
    normalized = value.strip()
    try:
        datetime.fromisoformat(normalized)
        return normalized
    except ValueError:
        pass

    lowered = " ".join(normalized.casefold().split())
    relative_days = (
        ("the day after tomorrow", 2),
        ("day after tomorrow", 2),
        ("tomorrow", 1),
        ("today", 0),
    )
    for phrase, offset in relative_days:
        if lowered == phrase or lowered.startswith(f"{phrase} "):
            time_text = lowered[len(phrase):].strip()
            if time_text.startswith("at "):
                time_text = time_text[3:].strip()
            if not time_text:
                raise HTTPException(400, "A reminder time is required.")
            for time_format in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I %p"):
                try:
                    reminder_time = datetime.strptime(time_text, time_format).time()
                    reminder_date = datetime.now().astimezone().date() + timedelta(days=offset)
                    return datetime.combine(reminder_date, reminder_time).isoformat(timespec="minutes")
                except ValueError:
                    continue
            raise HTTPException(
                400,
                "Use a relative date followed by a time, such as 'tomorrow at 15:00'.",
            )
    raise HTTPException(400, "remind_at must be ISO date-time or a relative date followed by a time.")


def _cookie_secure() -> bool:
    if os.getenv("RENDER") or os.getenv("VERCEL"):
        return True
    return os.getenv("HELPMATE_COOKIE_SECURE", "false").strip().casefold() in {
        "1", "true", "yes",
    }


def _cookie_samesite() -> str:
    value = os.getenv("HELPMATE_COOKIE_SAMESITE", "lax").strip().lower()
    return value if value in {"lax", "strict", "none"} else "lax"


def _cookie_domain() -> str | None:
    value = os.getenv("HELPMATE_COOKIE_DOMAIN", "").strip()
    return value or None


def _csrf_cookie_name() -> str:
    return os.getenv("HELPMATE_CSRF_COOKIE_NAME", "helpmate_csrf")


def _csrf_header_name() -> str:
    return os.getenv("HELPMATE_CSRF_HEADER_NAME", "X-CSRF-Token")


def _is_production() -> bool:
    return bool(os.getenv("RENDER") or os.getenv("VERCEL"))


def _validate_origin(request: Request) -> None:
    if not request.method or request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    supplied = origin or (referer.rstrip("/") if referer else None)
    if not supplied:
        return
    if supplied.rstrip("/") not in set(_configured_origins()):
        raise HTTPException(403, "Origin is not allowed.")


def _csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=_csrf_cookie_name(),
        value=token,
        httponly=False,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        max_age=int(os.getenv("HELPMATE_CSRF_COOKIE_MAX_AGE", str(24 * 60 * 60))),
        path="/",
    )


def _clear_csrf_cookie(response: Response) -> None:
    response.delete_cookie(
        key=_csrf_cookie_name(),
        httponly=False,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        path="/",
    )


def _require_csrf(request: Request) -> None:
    _validate_origin(request)
    cookie = request.cookies.get(_csrf_cookie_name())
    header_name = _csrf_header_name()
    supplied = request.headers.get(header_name)
    if not cookie or not supplied or not secrets.compare_digest(cookie, supplied):
        raise HTTPException(403, "CSRF validation failed.")


class InMemoryRateLimiter:
    def __init__(self) -> None:
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._events.clear()

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            events = [timestamp for timestamp in self._events.get(key, []) if timestamp > cutoff]
            if len(events) >= limit:
                self._events[key] = events
                return False
            events.append(now)
            self._events[key] = events
            return True


_rate_limiter = InMemoryRateLimiter()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    if request.client:
        return request.client.host
    return "unknown"


def _check_rate_limit(
    request: Request,
    endpoint: str,
    limit_name: str,
    default_limit: int,
    default_window: int,
    account: str = "",
) -> None:
    try:
        limit = max(1, int(os.getenv(limit_name, str(default_limit))))
    except ValueError:
        limit = default_limit
    window_seconds = default_window
    key = f"{endpoint}:{_client_ip(request)}:{account.strip().lower()}"
    if not _rate_limiter.allow(key, limit, window_seconds):
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
        )


def _set_refresh_cookie(
    response: Response,
    refresh_token: str,
) -> None:
    if _cookie_samesite() == "none" and not _cookie_secure():
        raise HTTPException(
            503,
            "Secure cookies are required when SameSite=None.",
        )
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        max_age=int(os.getenv("HELPMATE_REFRESH_TOKEN_COOKIE_MAX_AGE", str(7 * 24 * 60 * 60))),
        path="/api/auth",
    )
    _set_csrf_cookie(response, _csrf_token())


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        httponly=True,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        path="/api/auth",
    )


@app.post("/api/auth/register", status_code=201)
def auth_register(request: Request, payload: RegisterInput, response: Response):
    _validate_origin(request)
    _check_rate_limit(
        request,
        "register",
        "HELPMATE_REGISTER_RATE_LIMIT",
        5,
        3600,
        "",
    )
    result, refresh_token, _ = register_user(payload)
    _set_refresh_cookie(response, refresh_token)
    return result


@app.post("/api/auth/login")
def auth_login(request: Request, payload: LoginInput, response: Response):
    _validate_origin(request)
    _check_rate_limit(
        request,
        "login",
        "HELPMATE_LOGIN_RATE_LIMIT",
        10,
        60,
        payload.email,
    )
    result, refresh_token, _ = login_user(payload)
    _set_refresh_cookie(response, refresh_token)
    return result


@app.post("/api/auth/refresh")
def auth_refresh(
    request: Request,
    response: Response,
    refresh_token: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
):
    _check_rate_limit(
        request,
        "refresh",
        "HELPMATE_REFRESH_RATE_LIMIT",
        20,
        60,
    )
    _require_csrf(request)
    if not refresh_token:
        raise HTTPException(401, "Refresh session is required.")
    result, new_refresh_token, _ = rotate_refresh_token(refresh_token)
    _set_refresh_cookie(response, new_refresh_token)
    return result


@app.post("/api/auth/logout")
def auth_logout(
    request: Request,
    response: Response,
    user: CurrentUser,
    refresh_token: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
):
    _require_csrf(request)
    if refresh_token:
        revoke_refresh_token(refresh_token)
    revoke_all_refresh_tokens(user.id)
    _clear_refresh_cookie(response)
    _clear_csrf_cookie(response)
    return {"logged_out": True}


@app.get("/api/auth/me")
def auth_me(user: CurrentUser):
    return user


@app.post("/api/auth/verify/request")
def auth_verification_request(payload: VerificationRequestInput) -> dict[str, bool]:
    with _connect() as connection:
        row = connection.execute(
            "SELECT id FROM users WHERE email = ?",
            (payload.email.strip().lower(),),
        ).fetchone()
    if row is not None:
        issue_verification_token(int(row["id"]))
    return {"accepted": True}


@app.post("/api/auth/verify/confirm")
def auth_verification_confirm(payload: VerificationConfirmInput) -> dict[str, bool]:
    confirm_verification_token(payload.token)
    return {"verified": True}


@app.post("/api/auth/recovery/request")
def auth_recovery_request(payload: RecoveryRequestInput) -> dict[str, bool]:
    issue_recovery_token(payload.email)
    return {"accepted": True}


@app.post("/api/auth/recovery/confirm")
def auth_recovery_confirm(payload: RecoveryConfirmInput) -> dict[str, bool]:
    confirm_recovery_token(payload.token, payload.new_password)
    return {"recovered": True}


@app.post("/api/voice/session")
def create_voice_session(user: CurrentUser) -> VoiceSessionResult:
    return issue_voice_session(user.id)


@app.post("/api/voice/session/bind")
def bind_voice_session(
    payload: VoiceSessionBindInput,
    user: CurrentUser,
) -> dict[str, bool]:
    bind_voice_runner_token(user.id, payload.session_token, payload.runner_token)
    return {"bound": True}


@app.post("/api/voice/session/revoke")
def revoke_voice_session_endpoint(
    payload: VoiceSessionRevokeInput,
    user: CurrentUser,
) -> dict[str, bool]:
    revoke_voice_session(user.id, payload.session_token)
    return {"revoked": True}


@app.get("/api/health")
def health():
    return {"status": "ok", "assistant": "HelpMate AI"}


@app.get("/api/tasks")
def get_tasks(
    user: CurrentUser,
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks"
    clauses = ["user_id = ?"]
    values: tuple[object, ...] = (user.id,)
    if status != "all":
        clauses.append("status = ?")
        values += (status,)
    if due_date:
        clauses.append("due_date = ?")
        values += (_normalize_due_date(due_date),)
    query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskInput, user: CurrentUser):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    due_date = _normalize_due_date(payload.due_date)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO tasks "
            "(title, due_date, status, created_at, updated_at, user_id) "
            "VALUES (?, ?, 'pending', ?, ?, ?)",
            (title, due_date, now, now, user.id),
        )
    add_history(user.id, "task", f"Created task: {title}")
    return {"id": cursor.lastrowid, "title": title, "due_date": due_date, "status": "pending"}


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskUpdateInput, user: CurrentUser):
    fields: list[str] = []
    values: list[object] = []
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Task title cannot be empty.")
        fields.append("title = ?")
        values.append(title)
    if "due_date" in payload.model_fields_set:
        fields.append("due_date = ?")
        values.append(_normalize_due_date(payload.due_date))
    if not fields:
        raise HTTPException(400, "Provide a title or due date.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    fields.append("updated_at = ?")
    values.extend([now, task_id, user.id])
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE tasks SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Task not found.")
        row = connection.execute(
            "SELECT title, due_date FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user.id),
        ).fetchone()
    add_history(user.id, "task", f"Updated task: {row['title']}")
    return {"id": task_id, "title": row["title"], "due_date": row["due_date"]}


@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int, user: CurrentUser):
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE tasks SET status = 'completed', updated_at = ? "
            "WHERE id = ? AND user_id = ?",
            (now, task_id, user.id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history(user.id, "task", "Completed a task", f"Task ID {task_id}")
    return {"id": task_id, "status": "completed"}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int, user: CurrentUser):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user.id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history(user.id, "task", "Deleted a task", f"Task ID {task_id}")
    return {"deleted": True}


@app.get("/api/reminders")
def get_reminders(
    user: CurrentUser,
    status: Literal["pending", "completed", "all"] = "pending",
):
    query = "SELECT id, title, remind_at, status, created_at FROM reminders WHERE user_id = ?"
    values: tuple[object, ...] = (user.id,)
    if status != "all":
        query += " AND status = ?"
        values += (status,)
    query += " ORDER BY remind_at, id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/reminders", status_code=201)
def create_reminder(payload: ReminderInput, user: CurrentUser):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Reminder title is required.")
    remind_at = _normalize_reminder_datetime(payload.remind_at)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO reminders "
            "(title, remind_at, status, created_at, user_id) "
            "VALUES (?, ?, 'pending', ?, ?)",
            (title, remind_at, now, user.id),
        )
    add_history(user.id, "reminder", f"Created reminder: {title}")
    return {"id": cursor.lastrowid, "title": title, "remind_at": remind_at, "status": "pending"}


@app.patch("/api/reminders/{reminder_id}")
def update_reminder(reminder_id: int, payload: ReminderUpdateInput, user: CurrentUser):
    fields: list[str] = []
    values: list[object] = []
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Reminder title cannot be empty.")
        fields.append("title = ?")
        values.append(title)
    if "remind_at" in payload.model_fields_set:
        if payload.remind_at is None or not payload.remind_at.strip():
            raise HTTPException(400, "Reminder time cannot be empty.")
        fields.append("remind_at = ?")
        values.append(_normalize_reminder_datetime(payload.remind_at))
    if not fields:
        raise HTTPException(400, "Provide a title or reminder time.")
    values.extend([reminder_id, user.id])
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE reminders SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Reminder not found.")
        row = connection.execute(
            "SELECT id, title, remind_at, status FROM reminders "
            "WHERE id = ? AND user_id = ?",
            (reminder_id, user.id),
        ).fetchone()
    add_history(user.id, "reminder", f"Updated reminder: {row['title']}", f"Reminder ID {reminder_id}")
    return dict(row)


@app.post("/api/reminders/{reminder_id}/complete")
def complete_reminder(reminder_id: int, user: CurrentUser):
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE reminders SET status = 'completed' WHERE id = ? AND user_id = ?",
            (reminder_id, user.id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history(user.id, "reminder", "Completed a reminder", f"Reminder ID {reminder_id}")
    return {"id": reminder_id, "status": "completed"}


@app.delete("/api/reminders/{reminder_id}")
def delete_reminder(reminder_id: int, user: CurrentUser):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM reminders WHERE id = ? AND user_id = ?",
            (reminder_id, user.id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history(user.id, "reminder", "Deleted a reminder", f"Reminder ID {reminder_id}")
    return {"deleted": True}


@app.get("/api/notes")
def get_notes(user: CurrentUser, q: str = Query(default="", min_length=0)):
    sql = "SELECT id, title, content, created_at, updated_at FROM notes WHERE user_id = ?"
    values: tuple[object, ...] = (user.id,)
    if q.strip():
        sql += " AND (title LIKE ? OR content LIKE ?)"
        pattern = f"%{q.strip()}%"
        values += (pattern, pattern)
    sql += " ORDER BY updated_at DESC"
    with _connect() as connection:
        rows = connection.execute(sql, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/notes", status_code=201)
def create_note(payload: NoteInput, user: CurrentUser):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO notes "
            "(title, content, created_at, updated_at, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                payload.title.strip() if payload.title else None,
                content,
                now,
                now,
                user.id,
            ),
        )
    add_history(user.id, "note", "Saved a note")
    return {"id": cursor.lastrowid, "title": payload.title, "content": content}


@app.patch("/api/notes/{note_id}")
def update_note(note_id: int, payload: NoteInput, user: CurrentUser):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE notes SET title = ?, content = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ?",
            (
                payload.title.strip() if payload.title else None,
                content,
                now,
                note_id,
                user.id,
            ),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history(user.id, "note", "Updated a note", f"Note ID {note_id}")
    return {"id": note_id, "title": payload.title, "content": content}


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int, user: CurrentUser):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM notes WHERE id = ? AND user_id = ?",
            (note_id, user.id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history(user.id, "note", "Deleted a note", f"Note ID {note_id}")
    return {"deleted": True}


@app.get("/api/history")
def get_history(user: CurrentUser, limit: int = Query(default=100, ge=1, le=500)):
    return list_history(user.id, limit)


@app.delete("/api/conversation")
def clear_conversation(user: CurrentUser):
    with _connect() as connection:
        connection.execute(
            "DELETE FROM conversation_messages WHERE user_id = ?",
            (user.id,),
        )
    return {"cleared": True}


def require_service_token(
    authorization: str | None = Header(default=None),
    x_helpmate_service_token: str | None = Header(default=None),
) -> None:
    expected = os.getenv("HELPMATE_SERVICE_TOKEN", "").strip()
    if not expected:
        raise HTTPException(503, "Internal service authentication is not configured.")
    supplied = (x_helpmate_service_token or "").strip()
    if not supplied:
        scheme, separator, bearer_token = (authorization or "").partition(" ")
        if separator and scheme.casefold() == "bearer":
            supplied = bearer_token.strip()
    if (
        not supplied
        or not secrets.compare_digest(supplied, expected)
    ):
        raise HTTPException(401, "Invalid internal service credentials.")


def require_voice_scope(
    x_helpmate_session_token: str | None = Header(default=None),
) -> int:
    token = x_helpmate_session_token or ""
    try:
        return verify_voice_runner_token(token)
    except HTTPException as runner_error:
        try:
            return verify_voice_session(token)
        except HTTPException:
            raise runner_error


internal_router = APIRouter(
    prefix="/internal",
    dependencies=[
        Depends(require_service_token),
        Depends(require_voice_scope),
    ],
    include_in_schema=False,
)


@internal_router.get("/voice/session/verify")
def internal_verify_voice_session(user_id: int = Depends(require_voice_scope)):
    return {"verified": True, "user_id": user_id}


@internal_router.get("/tasks")
def internal_get_tasks(
    user_id: int = Depends(require_voice_scope),
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks WHERE user_id = ?"
    values: tuple[object, ...] = (user_id,)
    if status != "all":
        query += " AND status = ?"
        values += (status,)
    if due_date:
        query += " AND due_date = ?"
        values += (_normalize_due_date(due_date),)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@internal_router.post("/tasks", status_code=201)
def internal_create_task(
    payload: TaskInput,
    user_id: int = Depends(require_voice_scope),
):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    due_date = _normalize_due_date(payload.due_date)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO tasks "
            "(title, due_date, status, created_at, updated_at, user_id) "
            "VALUES (?, ?, 'pending', ?, ?, ?)",
            (title, due_date, now, now, user_id),
        )
    add_history(user_id, "task", f"Created task: {title}")
    return {"id": cursor.lastrowid, "title": title, "due_date": due_date, "status": "pending"}


@internal_router.patch("/tasks/{task_id}")
def internal_update_task(
    task_id: int,
    payload: TaskUpdateInput,
    user_id: int = Depends(require_voice_scope),
):
    fields: list[str] = []
    values: list[object] = []
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Task title cannot be empty.")
        fields.append("title = ?")
        values.append(title)
    if "due_date" in payload.model_fields_set:
        fields.append("due_date = ?")
        values.append(_normalize_due_date(payload.due_date))
    if not fields:
        raise HTTPException(400, "Provide a title or due date.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    fields.append("updated_at = ?")
    values.extend([now, task_id, user_id])
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE tasks SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Task not found.")
        row = connection.execute(
            "SELECT title, due_date FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
    add_history(user_id, "task", f"Updated task: {row['title']}")
    return {"id": task_id, "title": row["title"], "due_date": row["due_date"]}


@internal_router.post("/tasks/{task_id}/complete")
def internal_complete_task(
    task_id: int,
    user_id: int = Depends(require_voice_scope),
):
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE tasks SET status = 'completed', updated_at = ? "
            "WHERE id = ? AND user_id = ?",
            (now, task_id, user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history(user_id, "task", "Completed a task", f"Task ID {task_id}")
    return {"id": task_id, "status": "completed"}


@internal_router.delete("/tasks/{task_id}")
def internal_delete_task(
    task_id: int,
    user_id: int = Depends(require_voice_scope),
):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history(user_id, "task", "Deleted a task", f"Task ID {task_id}")
    return {"deleted": True}


@internal_router.get("/reminders")
def internal_get_reminders(
    user_id: int = Depends(require_voice_scope),
    status: Literal["pending", "completed", "all"] = "pending",
):
    query = "SELECT id, title, remind_at, status, created_at FROM reminders WHERE user_id = ?"
    values: tuple[object, ...] = (user_id,)
    if status != "all":
        query += " AND status = ?"
        values += (status,)
    query += " ORDER BY remind_at, id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@internal_router.post("/reminders", status_code=201)
def internal_create_reminder(
    payload: ReminderInput,
    user_id: int = Depends(require_voice_scope),
):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Reminder title is required.")
    remind_at = _normalize_reminder_datetime(payload.remind_at)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO reminders "
            "(title, remind_at, status, created_at, user_id) "
            "VALUES (?, ?, 'pending', ?, ?)",
            (title, remind_at, now, user_id),
        )
    add_history(user_id, "reminder", f"Created reminder: {title}")
    return {"id": cursor.lastrowid, "title": title, "remind_at": remind_at, "status": "pending"}


@internal_router.patch("/reminders/{reminder_id}")
def internal_update_reminder(
    reminder_id: int,
    payload: ReminderUpdateInput,
    user_id: int = Depends(require_voice_scope),
):
    fields: list[str] = []
    values: list[object] = []
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Reminder title cannot be empty.")
        fields.append("title = ?")
        values.append(title)
    if "remind_at" in payload.model_fields_set:
        if payload.remind_at is None or not payload.remind_at.strip():
            raise HTTPException(400, "Reminder time cannot be empty.")
        fields.append("remind_at = ?")
        values.append(_normalize_reminder_datetime(payload.remind_at))
    if not fields:
        raise HTTPException(400, "Provide a title or reminder time.")
    values.extend([reminder_id, user_id])
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE reminders SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Reminder not found.")
        row = connection.execute(
            "SELECT id, title, remind_at, status FROM reminders "
            "WHERE id = ? AND user_id = ?",
            (reminder_id, user_id),
        ).fetchone()
    add_history(user_id, "reminder", f"Updated reminder: {row['title']}", f"Reminder ID {reminder_id}")
    return dict(row)


@internal_router.post("/reminders/{reminder_id}/complete")
def internal_complete_reminder(
    reminder_id: int,
    user_id: int = Depends(require_voice_scope),
):
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE reminders SET status = 'completed' WHERE id = ? AND user_id = ?",
            (reminder_id, user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history(user_id, "reminder", "Completed a reminder", f"Reminder ID {reminder_id}")
    return {"id": reminder_id, "status": "completed"}


@internal_router.delete("/reminders/{reminder_id}")
def internal_delete_reminder(
    reminder_id: int,
    user_id: int = Depends(require_voice_scope),
):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM reminders WHERE id = ? AND user_id = ?",
            (reminder_id, user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history(user_id, "reminder", "Deleted a reminder", f"Reminder ID {reminder_id}")
    return {"deleted": True}


@internal_router.get("/notes")
def internal_get_notes(
    user_id: int = Depends(require_voice_scope),
    q: str = Query(default="", min_length=0),
):
    sql = "SELECT id, title, content, created_at, updated_at FROM notes WHERE user_id = ?"
    values: tuple[object, ...] = (user_id,)
    if q.strip():
        sql += " AND (title LIKE ? OR content LIKE ?)"
        pattern = f"%{q.strip()}%"
        values += (pattern, pattern)
    sql += " ORDER BY updated_at DESC"
    with _connect() as connection:
        rows = connection.execute(sql, values).fetchall()
    return [dict(row) for row in rows]


@internal_router.post("/notes", status_code=201)
def internal_create_note(
    payload: NoteInput,
    user_id: int = Depends(require_voice_scope),
):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO notes "
            "(title, content, created_at, updated_at, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                payload.title.strip() if payload.title else None,
                content,
                now,
                now,
                user_id,
            ),
        )
    add_history(user_id, "note", "Saved a note")
    return {"id": cursor.lastrowid, "title": payload.title, "content": content}


@internal_router.patch("/notes/{note_id}")
def internal_update_note(
    note_id: int,
    payload: NoteInput,
    user_id: int = Depends(require_voice_scope),
):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE notes SET title = ?, content = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ?",
            (
                payload.title.strip() if payload.title else None,
                content,
                now,
                note_id,
                user_id,
            ),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history(user_id, "note", "Updated a note", f"Note ID {note_id}")
    return {"id": note_id, "title": payload.title, "content": content}


@internal_router.delete("/notes/{note_id}")
def internal_delete_note(
    note_id: int,
    user_id: int = Depends(require_voice_scope),
):
    with _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM notes WHERE id = ? AND user_id = ?",
            (note_id, user_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history(user_id, "note", "Deleted a note", f"Note ID {note_id}")
    return {"deleted": True}


app.include_router(internal_router)


@app.post("/api/chat")
async def chat(payload: ChatInput, user: CurrentUser):
    message = payload.message.strip()
    if not message:
        raise HTTPException(400, "Message is required.")
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return {"reply": "Text chat is ready, but OPENROUTER_API_KEY is not configured.", "knowledge": []}
    knowledge = search_knowledge_base(message)
    snippets = [item["snippet"] for item in knowledge["results"]]
    client = AsyncOpenAI(api_key=api_key, base_url="https://openrouter.ai/api/v1")
    response = await client.chat.completions.create(
        model=os.getenv("OPENROUTER_LLM_MODEL", "openrouter/free"),
        messages=[
            {"role": "system", "content": "You are HelpMate AI, a warm, concise everyday assistant."},
            {"role": "system", "content": "Relevant local knowledge:\n" + "\n".join(snippets)},
            {"role": "user", "content": message},
        ],
    )
    reply = response.choices[0].message.content or "I could not generate a response."
    return {"reply": reply, "knowledge": knowledge["results"]}
