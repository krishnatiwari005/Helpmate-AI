"""Small FastAPI service for the HelpMate dashboard."""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from openai import AsyncOpenAI
from pydantic import BaseModel

from src.voice_agent.config import load_local_environment
from src.voice_agent.database import _connect
from src.voice_agent.history import add_history, list_history
from src.voice_agent.knowledge_base import search_knowledge_base

load_local_environment()

app = FastAPI(title="HelpMate AI", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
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


def require_service_token(authorization: str | None = Header(default=None)) -> None:
    expected = os.getenv("HELPMATE_SERVICE_TOKEN", "").strip()
    if not expected:
        raise HTTPException(503, "Internal service authentication is not configured.")

    scheme, separator, supplied = (authorization or "").partition(" ")
    if (
        not separator
        or scheme.casefold() != "bearer"
        or not secrets.compare_digest(supplied.strip(), expected)
    ):
        raise HTTPException(401, "Invalid internal service credentials.")


internal_router = APIRouter(
    prefix="/internal",
    dependencies=[Depends(require_service_token)],
    include_in_schema=False,
)


@app.get("/api/health")
def health():
    return {"status": "ok", "assistant": "HelpMate AI"}


@app.get("/api/tasks")
def get_tasks(
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks"
    clauses: list[str] = []
    values: tuple[object, ...] = ()
    if status != "all":
        clauses.append("status = ?")
        values += (status,)
    if due_date:
        clauses.append("due_date = ?")
        values += (_normalize_due_date(due_date),)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskInput):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    due_date = _normalize_due_date(payload.due_date)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO tasks (title, due_date, status, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
            (title, due_date, now, now),
        )
    add_history("task", f"Created task: {title}")
    return {"id": cursor.lastrowid, "title": title, "due_date": due_date, "status": "pending"}


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskUpdateInput):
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
    values.extend([now, task_id])
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Task not found.")
        row = connection.execute(
            "SELECT title, due_date FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    title = row["title"]
    add_history("task", f"Updated task: {title}")
    return {"id": task_id, "title": title, "due_date": row["due_date"]}


@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int):
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE tasks SET status = 'completed', updated_at = ? WHERE id = ?",
            (now, task_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history("task", "Completed a task", f"Task ID {task_id}")
    return {"id": task_id, "status": "completed"}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int):
    with _connect() as connection:
        cursor = connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history("task", "Deleted a task", f"Task ID {task_id}")
    return {"deleted": True}


@app.get("/api/reminders")
def get_reminders(status: Literal["pending", "completed", "all"] = "pending"):
    query = "SELECT id, title, remind_at, status, created_at FROM reminders"
    values: tuple[object, ...] = ()
    if status != "all":
        query += " WHERE status = ?"
        values = (status,)
    query += " ORDER BY remind_at, id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/reminders", status_code=201)
def create_reminder(payload: ReminderInput):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Reminder title is required.")
    remind_at = _normalize_reminder_datetime(payload.remind_at)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO reminders (title, remind_at, status, created_at) VALUES (?, ?, 'pending', ?)",
            (title, remind_at, now),
        )
    add_history("reminder", f"Created reminder: {title}")
    return {"id": cursor.lastrowid, "title": title, "remind_at": remind_at, "status": "pending"}


@app.patch("/api/reminders/{reminder_id}")
def update_reminder(reminder_id: int, payload: ReminderUpdateInput):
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

    values.append(reminder_id)
    with _connect() as connection:
        cursor = connection.execute(
            f"UPDATE reminders SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "Reminder not found.")
        row = connection.execute(
            "SELECT id, title, remind_at, status FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    add_history("reminder", f"Updated reminder: {row['title']}", f"Reminder ID {reminder_id}")
    return dict(row)


@app.post("/api/reminders/{reminder_id}/complete")
def complete_reminder(reminder_id: int):
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE reminders SET status = 'completed' WHERE id = ?",
            (reminder_id,),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history("reminder", "Completed a reminder", f"Reminder ID {reminder_id}")
    return {"id": reminder_id, "status": "completed"}


@app.delete("/api/reminders/{reminder_id}")
def delete_reminder(reminder_id: int):
    with _connect() as connection:
        cursor = connection.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
    if cursor.rowcount == 0:
        raise HTTPException(404, "Reminder not found.")
    add_history("reminder", "Deleted a reminder", f"Reminder ID {reminder_id}")
    return {"deleted": True}


@app.get("/api/notes")
def get_notes(q: str = Query(default="", min_length=0)):
    sql = "SELECT id, title, content, created_at, updated_at FROM notes"
    values: tuple[object, ...] = ()
    if q.strip():
        sql += " WHERE title LIKE ? OR content LIKE ?"
        pattern = f"%{q.strip()}%"
        values = (pattern, pattern)
    sql += " ORDER BY updated_at DESC"
    with _connect() as connection:
        rows = connection.execute(sql, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/notes", status_code=201)
def create_note(payload: NoteInput):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO notes (title, content, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (payload.title.strip() if payload.title else None, content, now, now),
        )
    add_history("note", "Saved a note")
    return {"id": cursor.lastrowid, "title": payload.title, "content": content}


@app.patch("/api/notes/{note_id}")
def update_note(note_id: int, payload: NoteInput):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "Note content is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE notes SET title = ?, content = ?, updated_at = ? WHERE id = ?",
            (payload.title.strip() if payload.title else None, content, now, note_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history("note", "Updated a note", f"Note ID {note_id}")
    return {"id": note_id, "title": payload.title, "content": content}


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int):
    with _connect() as connection:
        cursor = connection.execute("DELETE FROM notes WHERE id = ?", (note_id,))
    if cursor.rowcount == 0:
        raise HTTPException(404, "Note not found.")
    add_history("note", "Deleted a note", f"Note ID {note_id}")
    return {"deleted": True}


@app.get("/api/history")
def get_history(limit: int = Query(default=100, ge=1, le=500)):
    return list_history(limit)


@app.delete("/api/conversation")
def clear_conversation():
    with _connect() as connection:
        connection.execute("DELETE FROM conversation_messages")
    return {"cleared": True}


@internal_router.get("/tasks")
def internal_get_tasks(
    status: Literal["pending", "completed", "all"] = "all",
    due_date: str | None = None,
):
    return get_tasks(status, due_date)


@internal_router.post("/tasks", status_code=201)
def internal_create_task(payload: TaskInput):
    return create_task(payload)


@internal_router.patch("/tasks/{task_id}")
def internal_update_task(task_id: int, payload: TaskUpdateInput):
    return update_task(task_id, payload)


@internal_router.post("/tasks/{task_id}/complete")
def internal_complete_task(task_id: int):
    return complete_task(task_id)


@internal_router.delete("/tasks/{task_id}")
def internal_delete_task(task_id: int):
    return delete_task(task_id)


@internal_router.get("/reminders")
def internal_get_reminders(status: Literal["pending", "completed", "all"] = "pending"):
    return get_reminders(status)


@internal_router.post("/reminders", status_code=201)
def internal_create_reminder(payload: ReminderInput):
    return create_reminder(payload)


@internal_router.patch("/reminders/{reminder_id}")
def internal_update_reminder(reminder_id: int, payload: ReminderUpdateInput):
    return update_reminder(reminder_id, payload)


@internal_router.post("/reminders/{reminder_id}/complete")
def internal_complete_reminder(reminder_id: int):
    return complete_reminder(reminder_id)


@internal_router.delete("/reminders/{reminder_id}")
def internal_delete_reminder(reminder_id: int):
    return delete_reminder(reminder_id)


@internal_router.get("/notes")
def internal_get_notes(q: str = Query(default="", min_length=0)):
    return get_notes(q)


@internal_router.post("/notes", status_code=201)
def internal_create_note(payload: NoteInput):
    return create_note(payload)


@internal_router.patch("/notes/{note_id}")
def internal_update_note(note_id: int, payload: NoteInput):
    return update_note(note_id, payload)


@internal_router.delete("/notes/{note_id}")
def internal_delete_note(note_id: int):
    return delete_note(note_id)


app.include_router(internal_router)


@app.post("/api/chat")
async def chat(payload: ChatInput):
    message = payload.message.strip()
    if not message:
        raise HTTPException(400, "Message is required.")
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        reply = "Text chat is ready, but OPENROUTER_API_KEY is not configured."
        return {"reply": reply, "knowledge": []}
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
