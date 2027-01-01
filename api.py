"""FastAPI application for HelpMate dashboard, authentication, and internal tools."""

from __future__ import annotations

import os
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.voice_agent.auth import (
    AuthResult,
    CurrentUser,
    LoginInput,
    RecoveryConfirmInput,
    RecoveryRequestInput,
    REFRESH_COOKIE_NAME,
    RegisterInput,
    UserTimezoneInput,
    VoiceSessionBindInput,
    VoiceSessionRevokeInput,
    VoiceSessionResult,
    bind_voice_runner_token,
    confirm_recovery_token,
    issue_recovery_token,
    issue_voice_session,
    login_user,
    register_user,
    revoke_all_refresh_tokens,
    revoke_refresh_token,
    revoke_voice_session,
    rotate_refresh_token,
    verify_voice_runner_token,
    verify_voice_session,
    update_user_timezone,
)
from src.voice_agent.config import load_local_environment
from src.voice_agent.database import get_db, get_engine
from src.voice_agent.email_service import (
    EmailDeliveryError,
    email_is_configured,
    send_recovery_email,
)
from src.voice_agent.db_models import (
    ConversationMessage,
    History,
    Note,
    Reminder,
    Task,
    User,
)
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


from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        with get_engine().connect():
            pass
    except Exception as exc:
        raise RuntimeError("PostgreSQL configuration or connection failed.") from exc
    yield


app = FastAPI(title="HelpMate AI", version="3.0", lifespan=lifespan)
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


def _now() -> datetime:
    return datetime.now().astimezone()


def _normalize_due_date(value: str | None):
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
        return target
    try:
        return datetime.strptime(normalized, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(400, "due_date must use YYYY-MM-DD or a supported relative date.") from exc


def _local_wall_time(value: datetime, timezone_name: str) -> datetime:
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(400, "Set a valid IANA timezone before scheduling reminders.") from exc

    first = value.replace(tzinfo=zone, fold=0)
    second = value.replace(tzinfo=zone, fold=1)
    first_round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    second_round_trip = second.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if first_round_trip != value or second_round_trip != value:
        raise HTTPException(
            400,
            "That local time does not exist because of a daylight-saving transition. Choose another time.",
        )
    if first.utcoffset() != second.utcoffset():
        raise HTTPException(
            400,
            "That local time occurs twice because of a daylight-saving transition. Choose a different time.",
        )
    return first.astimezone(UTC)


def _normalize_reminder_datetime(value: str, timezone_name: str | None) -> datetime:
    normalized = value.strip()
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
        if not timezone_name:
            raise HTTPException(400, "Set your timezone before scheduling a local reminder time.")
        return _local_wall_time(parsed, timezone_name)
    except HTTPException:
        raise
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
            if not timezone_name:
                raise HTTPException(400, "Set your timezone before scheduling a local reminder time.")
            for time_format in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I %p"):
                try:
                    reminder_time = datetime.strptime(time_text, time_format).time()
                    zone = ZoneInfo(timezone_name)
                    reminder_date = datetime.now(zone).date() + timedelta(days=offset)
                    return _local_wall_time(
                        datetime.combine(reminder_date, reminder_time), timezone_name
                    )
                except ValueError:
                    continue
            raise HTTPException(400, "Use a relative date followed by a time, such as 'tomorrow at 15:00'.")
    raise HTTPException(400, "remind_at must be ISO date-time or a relative date followed by a time.")


def _reminder_response(row: Reminder) -> dict[str, object]:
    return {
        "id": row.id,
        "title": row.title,
        "remind_at": _dt_text(row.remind_at.astimezone(UTC)),
        "timezone_name": row.timezone_name,
        "status": row.status,
        "delivery_status": row.delivery_status,
        "delivery_attempt_count": row.delivery_attempt_count,
        "delivered_at": _dt_text(row.delivered_at) if row.delivered_at else None,
        "last_delivery_error_category": row.last_delivery_error_category,
        "created_at": _dt_text(row.created_at),
    }


def _due_text(value) -> str | None:
    return value.isoformat() if value is not None else None


def _dt_text(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _cookie_secure() -> bool:
    if os.getenv("RENDER") or os.getenv("VERCEL"):
        return True
    return os.getenv("HELPMATE_COOKIE_SECURE", "false").strip().casefold() in {"1", "true", "yes"}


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


def _validate_origin(request: Request) -> None:
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    supplied = origin or (referer.rstrip("/") if referer else None)
    if supplied and supplied.rstrip("/") not in set(_configured_origins()):
        raise HTTPException(403, "Origin is not allowed.")


def _set_refresh_cookie(response: Response, refresh_token: str) -> None:
    if _cookie_samesite() == "none" and not _cookie_secure():
        raise HTTPException(503, "Secure cookies are required when SameSite=None.")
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
    response.set_cookie(
        key=_csrf_cookie_name(),
        value=secrets.token_urlsafe(32),
        httponly=False,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        max_age=int(os.getenv("HELPMATE_CSRF_COOKIE_MAX_AGE", str(24 * 60 * 60))),
        path="/",
    )


def _clear_cookies(response: Response) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        httponly=True,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        domain=_cookie_domain(),
        path="/api/auth",
    )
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
    supplied = request.headers.get(_csrf_header_name())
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
    return forwarded or (request.client.host if request.client else "unknown")


def _check_rate_limit(
    request: Request,
    endpoint: str,
    limit_name: str,
    default_limit: int,
    window_seconds: int,
) -> None:
    try:
        limit = max(1, int(os.getenv(limit_name, str(default_limit))))
    except ValueError:
        limit = default_limit
    key = f"{endpoint}:{_client_ip(request)}"
    if not _rate_limiter.allow(key, limit, window_seconds):
        raise HTTPException(429, "Too many requests. Please try again later.")


@app.post("/api/auth/register", status_code=201)
def auth_register(
    request: Request,
    payload: RegisterInput,
    db: Session = Depends(get_db),
):
    _validate_origin(request)
    _check_rate_limit(request, "register", "HELPMATE_REGISTER_RATE_LIMIT", 5, 3600)
    user = register_user(db, payload)
    return {"user": user}


@app.post("/api/auth/login")
def auth_login(
    request: Request,
    payload: LoginInput,
    response: Response,
    db: Session = Depends(get_db),
):
    _validate_origin(request)
    _check_rate_limit(request, "login", "HELPMATE_LOGIN_RATE_LIMIT", 10, 60)
    result, refresh_token, _ = login_user(db, payload)
    _set_refresh_cookie(response, refresh_token)
    return result


@app.post("/api/auth/refresh")
def auth_refresh(
    request: Request,
    response: Response,
    refresh_token: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    db: Session = Depends(get_db),
):
    _check_rate_limit(request, "refresh", "HELPMATE_REFRESH_RATE_LIMIT", 20, 60)
    _require_csrf(request)
    if not refresh_token:
        raise HTTPException(401, "Refresh session is required.")
    result, new_refresh_token, _ = rotate_refresh_token(db, refresh_token)
    _set_refresh_cookie(response, new_refresh_token)
    return result


@app.post("/api/auth/logout")
def auth_logout(
    request: Request,
    response: Response,
    user: CurrentUser,
    refresh_token: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    db: Session = Depends(get_db),
):
    _require_csrf(request)
    if refresh_token:
        revoke_refresh_token(db, refresh_token)
    revoke_all_refresh_tokens(db, user.id)
    _clear_cookies(response)
    return {"logged_out": True}


@app.get("/api/auth/me")
def auth_me(user: CurrentUser):
    return user


def _send_account_email(sender, email: str, name: str, token: str) -> None:
    if not email_is_configured():
        logger.warning("Account email not sent: category=smtp_not_configured")
        return
    try:
        sender(email, name, token)
    except EmailDeliveryError as exc:
        logger.warning("Account email not sent: category={}", exc.category)
    except Exception:
        logger.warning("Account email provider failed: category=email_provider_error")


@app.put("/api/account/timezone")
def set_account_timezone(
    payload: UserTimezoneInput,
    user: CurrentUser,
    db: Session = Depends(get_db),
):
    return update_user_timezone(db, user.id, payload.timezone_name)


@app.post("/api/auth/recovery/request")
def auth_recovery_request(
    request: Request,
    payload: RecoveryRequestInput,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    _validate_origin(request)
    _check_rate_limit(request, "recovery_request", "HELPMATE_RECOVERY_REQUEST_RATE_LIMIT", 5, 3600)
    token = issue_recovery_token(db, payload.email)
    if token:
        user = db.scalar(
            select(User).where(User.email == payload.email.strip().lower())
        )
        if user is not None:
            _send_account_email(send_recovery_email, user.email, user.name, token)
    return {"accepted": True}


@app.post("/api/auth/recovery/confirm")
def auth_recovery_confirm(
    request: Request,
    payload: RecoveryConfirmInput,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    _validate_origin(request)
    _check_rate_limit(request, "recovery_confirm", "HELPMATE_RECOVERY_CONFIRM_RATE_LIMIT", 10, 60)
    confirm_recovery_token(db, payload.token, payload.new_password)
    return {"recovered": True}


@app.post("/api/voice/session")
def create_voice_session(
    user: CurrentUser,
    db: Session = Depends(get_db),
) -> VoiceSessionResult:
    return issue_voice_session(db, user.id)


@app.post("/api/voice/session/bind")
def bind_voice_session(
    payload: VoiceSessionBindInput,
    user: CurrentUser,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    bind_voice_runner_token(db, user.id, payload.session_token, payload.runner_token)
    return {"bound": True}


@app.post("/api/voice/session/revoke")
def revoke_voice_session_endpoint(
    payload: VoiceSessionRevokeInput,
    user: CurrentUser,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    revoke_voice_session(db, user.id, payload.session_token)
    return {"revoked": True}


@app.get("/api/health")
def health():
    return {"status": "ok", "assistant": "HelpMate AI"}


@app.get("/api/tasks")
def get_tasks(
    user: CurrentUser,
    db: Session = Depends(get_db),
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    statement = select(Task).where(Task.user_id == user.id)
    if status != "all":
        statement = statement.where(Task.status == status)
    if due_date:
        statement = statement.where(Task.due_date == _normalize_due_date(due_date))
    statement = statement.order_by(Task.due_date.asc().nullslast(), Task.id.asc())
    rows = db.scalars(statement).all()
    return [{
        "id": row.id,
        "title": row.title,
        "due_date": _due_text(row.due_date),
        "status": row.status,
        "created_at": _dt_text(row.created_at),
        "updated_at": _dt_text(row.updated_at),
    } for row in rows]


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskInput, user: CurrentUser, db: Session = Depends(get_db)):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    now = _now()
    row = Task(
        title=title,
        due_date=_normalize_due_date(payload.due_date),
        status="pending",
        created_at=now,
        updated_at=now,
        user_id=user.id,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user.id, "task", f"Created task: {title}")
    db.commit()
    return {"id": row.id, "title": title, "due_date": _due_text(row.due_date), "status": "pending"}


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskUpdateInput, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    changed = False
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Task title cannot be empty.")
        row.title = title
        changed = True
    if "due_date" in payload.model_fields_set:
        row.due_date = _normalize_due_date(payload.due_date)
        changed = True
    if not changed:
        raise HTTPException(400, "Provide a title or due date.")
    row.updated_at = _now()
    add_history(db, user.id, "task", f"Updated task: {row.title}")
    db.commit()
    return {"id": row.id, "title": row.title, "due_date": _due_text(row.due_date)}


@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    row.status = "completed"
    row.updated_at = _now()
    add_history(db, user.id, "task", "Completed a task", f"Task ID {task_id}")
    db.commit()
    return {"id": task_id, "status": "completed"}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    db.delete(row)
    add_history(db, user.id, "task", "Deleted a task", f"Task ID {task_id}")
    db.commit()
    return {"deleted": True}


@app.get("/api/reminders")
def get_reminders(
    user: CurrentUser,
    db: Session = Depends(get_db),
    status: Literal["pending", "completed", "all"] = "pending",
):
    statement = select(Reminder).where(Reminder.user_id == user.id)
    if status != "all":
        statement = statement.where(Reminder.status == status)
    rows = db.scalars(statement.order_by(Reminder.remind_at.asc(), Reminder.id.asc())).all()
    return [_reminder_response(row) for row in rows]


@app.post("/api/reminders", status_code=201)
def create_reminder(payload: ReminderInput, user: CurrentUser, db: Session = Depends(get_db)):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Reminder title is required.")
    remind_at = _normalize_reminder_datetime(payload.remind_at, user.timezone_name)
    now = _now()
    row = Reminder(
        title=title,
        remind_at=remind_at,
        timezone_name=user.timezone_name,
        status="pending",
        created_at=now,
        user_id=user.id,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user.id, "reminder", f"Created reminder: {title}")
    db.commit()
    return _reminder_response(row)


@app.patch("/api/reminders/{reminder_id}")
def update_reminder(reminder_id: int, payload: ReminderUpdateInput, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    changed = False
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Reminder title cannot be empty.")
        row.title = title
        changed = True
    if "remind_at" in payload.model_fields_set:
        if payload.remind_at is None or not payload.remind_at.strip():
            raise HTTPException(400, "Reminder time cannot be empty.")
        row.remind_at = _normalize_reminder_datetime(payload.remind_at, user.timezone_name)
        row.timezone_name = user.timezone_name
        row.delivery_status = "scheduled"
        row.delivery_attempt_count = 0
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
        row.delivered_at = None
        row.last_delivery_error_category = None
        changed = True
    elif "title" in payload.model_fields_set and row.delivery_status in {
        "scheduled", "retrying", "not_configured", "failed"
    }:
        row.delivery_status = "scheduled"
        row.delivery_attempt_count = 0
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
        row.delivered_at = None
        row.last_delivery_error_category = None
    if not changed:
        raise HTTPException(400, "Provide a title or reminder time.")
    add_history(db, user.id, "reminder", f"Updated reminder: {row.title}", f"Reminder ID {reminder_id}")
    db.commit()
    return _reminder_response(row)


@app.post("/api/reminders/{reminder_id}/complete")
def complete_reminder(reminder_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    row.status = "completed"
    if row.delivery_status in {"scheduled", "retrying", "not_configured", "sending"}:
        row.delivery_status = "cancelled"
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
    add_history(db, user.id, "reminder", "Completed a reminder", f"Reminder ID {reminder_id}")
    db.commit()
    return {"id": reminder_id, "status": "completed"}


@app.delete("/api/reminders/{reminder_id}")
def delete_reminder(reminder_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    db.delete(row)
    add_history(db, user.id, "reminder", "Deleted a reminder", f"Reminder ID {reminder_id}")
    db.commit()
    return {"deleted": True}


@app.get("/api/notes")
def get_notes(user: CurrentUser, q: str = Query(default="", min_length=0), db: Session = Depends(get_db)):
    statement = select(Note).where(Note.user_id == user.id)
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(Note.title.ilike(pattern) | Note.content.ilike(pattern))
    rows = db.scalars(statement.order_by(Note.updated_at.desc())).all()
    return [{
        "id": row.id,
        "title": row.title,
        "content": row.content,
        "created_at": _dt_text(row.created_at),
        "updated_at": _dt_text(row.updated_at),
    } for row in rows]


@app.post("/api/notes", status_code=201)
def create_note(payload: NoteInput, user: CurrentUser, db: Session = Depends(get_db)):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = _now()
    row = Note(
        title=payload.title.strip() if payload.title else None,
        content=content,
        created_at=now,
        updated_at=now,
        user_id=user.id,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user.id, "note", "Saved a note")
    db.commit()
    return {"id": row.id, "title": row.title, "content": content}


@app.patch("/api/notes/{note_id}")
def update_note(note_id: int, payload: NoteInput, user: CurrentUser, db: Session = Depends(get_db)):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    row = db.scalar(select(Note).where(Note.id == note_id, Note.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Note not found.")
    row.title = payload.title.strip() if payload.title else None
    row.content = content
    row.updated_at = _now()
    add_history(db, user.id, "note", "Updated a note", f"Note ID {note_id}")
    db.commit()
    return {"id": row.id, "title": row.title, "content": content}


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    row = db.scalar(select(Note).where(Note.id == note_id, Note.user_id == user.id))
    if row is None:
        raise HTTPException(404, "Note not found.")
    db.delete(row)
    add_history(db, user.id, "note", "Deleted a note", f"Note ID {note_id}")
    db.commit()
    return {"deleted": True}


@app.get("/api/history")
def get_history(user: CurrentUser, limit: int = Query(default=100, ge=1, le=500), db: Session = Depends(get_db)):
    return list_history(db, user.id, limit)


@app.delete("/api/conversation")
def clear_conversation(user: CurrentUser, db: Session = Depends(get_db)):
    rows = db.scalars(select(ConversationMessage).where(ConversationMessage.user_id == user.id)).all()
    for row in rows:
        db.delete(row)
    db.commit()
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
    if not supplied or not secrets.compare_digest(supplied, expected):
        raise HTTPException(401, "Invalid internal service credentials.")


def require_voice_scope(
    db: Session = Depends(get_db),
    x_helpmate_session_token: str | None = Header(default=None),
) -> int:
    token = x_helpmate_session_token or ""
    try:
        return verify_voice_runner_token(db, token)
    except HTTPException as runner_error:
        try:
            return verify_voice_session(db, token)
        except HTTPException:
            raise runner_error


internal_router = APIRouter(
    prefix="/internal",
    dependencies=[Depends(require_service_token), Depends(require_voice_scope)],
    include_in_schema=False,
)


def _internal_task_row(row: Task) -> dict[str, object]:
    return {
        "id": row.id,
        "title": row.title,
        "due_date": _due_text(row.due_date),
        "status": row.status,
        "created_at": _dt_text(row.created_at),
        "updated_at": _dt_text(row.updated_at),
    }


@internal_router.get("/voice/session/verify")
def internal_verify_voice_session(
    user_id: int = Depends(require_voice_scope),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, "Valid voice session credentials are required.")
    return {"verified": True, "user_id": user_id, "timezone_name": user.timezone_name}


@internal_router.get("/tasks")
def internal_get_tasks(
    user_id: int = Depends(require_voice_scope),
    db: Session = Depends(get_db),
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    statement = select(Task).where(Task.user_id == user_id)
    if status != "all":
        statement = statement.where(Task.status == status)
    if due_date:
        statement = statement.where(Task.due_date == _normalize_due_date(due_date))
    rows = db.scalars(statement.order_by(Task.due_date.asc().nullslast(), Task.id.asc())).all()
    return [_internal_task_row(row) for row in rows]


@internal_router.post("/tasks", status_code=201)
def internal_create_task(payload: TaskInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    now = _now()
    row = Task(title=title, due_date=_normalize_due_date(payload.due_date), status="pending", created_at=now, updated_at=now, user_id=user_id)
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user_id, "task", f"Created task: {title}")
    db.commit()
    return _internal_task_row(row)


@internal_router.patch("/tasks/{task_id}")
def internal_update_task(task_id: int, payload: TaskUpdateInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Task title cannot be empty.")
        row.title = title
    if "due_date" in payload.model_fields_set:
        row.due_date = _normalize_due_date(payload.due_date)
    if "title" not in payload.model_fields_set and "due_date" not in payload.model_fields_set:
        raise HTTPException(400, "Provide a title or due date.")
    row.updated_at = _now()
    add_history(db, user_id, "task", f"Updated task: {row.title}")
    db.commit()
    return _internal_task_row(row)


@internal_router.post("/tasks/{task_id}/complete")
def internal_complete_task(task_id: int, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    row.status = "completed"
    row.updated_at = _now()
    add_history(db, user_id, "task", "Completed a task", f"Task ID {task_id}")
    db.commit()
    return {"id": task_id, "status": "completed"}


@internal_router.delete("/tasks/{task_id}")
def internal_delete_task(task_id: int, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Task not found.")
    db.delete(row)
    add_history(db, user_id, "task", "Deleted a task", f"Task ID {task_id}")
    db.commit()
    return {"deleted": True}


@internal_router.get("/reminders")
def internal_get_reminders(user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db), status: Literal["pending", "completed", "all"] = "pending"):
    statement = select(Reminder).where(Reminder.user_id == user_id)
    if status != "all":
        statement = statement.where(Reminder.status == status)
    rows = db.scalars(statement.order_by(Reminder.remind_at.asc(), Reminder.id.asc())).all()
    return [_reminder_response(row) for row in rows]


@internal_router.post("/reminders", status_code=201)
def internal_create_reminder(payload: ReminderInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Reminder title is required.")
    user = db.get(User, user_id)
    if user is None or not user.timezone_name:
        raise HTTPException(400, "Set your timezone before scheduling a reminder.")
    row = Reminder(
        title=title,
        remind_at=_normalize_reminder_datetime(payload.remind_at, user.timezone_name),
        timezone_name=user.timezone_name,
        status="pending",
        created_at=_now(),
        user_id=user_id,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user_id, "reminder", f"Created reminder: {title}")
    db.commit()
    return _reminder_response(row)


@internal_router.patch("/reminders/{reminder_id}")
def internal_update_reminder(reminder_id: int, payload: ReminderUpdateInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    if "title" in payload.model_fields_set:
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(400, "Reminder title cannot be empty.")
        row.title = title
    if "remind_at" in payload.model_fields_set:
        if payload.remind_at is None or not payload.remind_at.strip():
            raise HTTPException(400, "Reminder time cannot be empty.")
        user = db.get(User, user_id)
        if user is None or not user.timezone_name:
            raise HTTPException(400, "Set your timezone before scheduling a reminder.")
        row.remind_at = _normalize_reminder_datetime(payload.remind_at, user.timezone_name)
        row.timezone_name = user.timezone_name
        row.delivery_status = "scheduled"
        row.delivery_attempt_count = 0
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
        row.delivered_at = None
        row.last_delivery_error_category = None
    elif "title" in payload.model_fields_set and row.delivery_status in {
        "scheduled", "retrying", "not_configured", "failed"
    }:
        row.delivery_status = "scheduled"
        row.delivery_attempt_count = 0
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
        row.delivered_at = None
        row.last_delivery_error_category = None
    if "title" not in payload.model_fields_set and "remind_at" not in payload.model_fields_set:
        raise HTTPException(400, "Provide a title or reminder time.")
    add_history(db, user_id, "reminder", f"Updated reminder: {row.title}", f"Reminder ID {reminder_id}")
    db.commit()
    return _reminder_response(row)


@internal_router.post("/reminders/{reminder_id}/complete")
def internal_complete_reminder(reminder_id: int, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    row.status = "completed"
    if row.delivery_status in {"scheduled", "retrying", "not_configured", "sending"}:
        row.delivery_status = "cancelled"
        row.next_attempt_at = None
        row.delivery_claim_expires_at = None
    add_history(db, user_id, "reminder", "Completed a reminder", f"Reminder ID {reminder_id}")
    db.commit()
    return {"id": reminder_id, "status": "completed"}


@internal_router.delete("/reminders/{reminder_id}")
def internal_delete_reminder(reminder_id: int, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Reminder).where(Reminder.id == reminder_id, Reminder.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Reminder not found.")
    db.delete(row)
    add_history(db, user_id, "reminder", "Deleted a reminder", f"Reminder ID {reminder_id}")
    db.commit()
    return {"deleted": True}


@internal_router.get("/notes")
def internal_get_notes(user_id: int = Depends(require_voice_scope), q: str = Query(default="", min_length=0), db: Session = Depends(get_db)):
    statement = select(Note).where(Note.user_id == user_id)
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(Note.title.ilike(pattern) | Note.content.ilike(pattern))
    rows = db.scalars(statement.order_by(Note.updated_at.desc())).all()
    return [{"id": row.id, "title": row.title, "content": row.content, "created_at": _dt_text(row.created_at), "updated_at": _dt_text(row.updated_at)} for row in rows]


@internal_router.post("/notes", status_code=201)
def internal_create_note(payload: NoteInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = _now()
    row = Note(title=payload.title.strip() if payload.title else None, content=content, created_at=now, updated_at=now, user_id=user_id)
    db.add(row)
    db.flush()
    db.refresh(row)
    add_history(db, user_id, "note", "Saved a note")
    db.commit()
    return {"id": row.id, "title": row.title, "content": content}


@internal_router.patch("/notes/{note_id}")
def internal_update_note(note_id: int, payload: NoteInput, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    row = db.scalar(select(Note).where(Note.id == note_id, Note.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Note not found.")
    row.title = payload.title.strip() if payload.title else None
    row.content = content
    row.updated_at = _now()
    add_history(db, user_id, "note", "Updated a note", f"Note ID {note_id}")
    db.commit()
    return {"id": row.id, "title": row.title, "content": content}


@internal_router.delete("/notes/{note_id}")
def internal_delete_note(note_id: int, user_id: int = Depends(require_voice_scope), db: Session = Depends(get_db)):
    row = db.scalar(select(Note).where(Note.id == note_id, Note.user_id == user_id))
    if row is None:
        raise HTTPException(404, "Note not found.")
    db.delete(row)
    add_history(db, user_id, "note", "Deleted a note", f"Note ID {note_id}")
    db.commit()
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
