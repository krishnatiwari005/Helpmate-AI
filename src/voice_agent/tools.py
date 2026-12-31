"""Personal task, reminder, note, and knowledge tools for HelpMate AI."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pipecat.services.llm_service import FunctionCallParams

from .config import DATA_DIR, PROJECT_DIR
from .knowledge_base import search_knowledge_base

HELPMATE_SYSTEM_PROMPT = """
# Personality

You are HelpMate AI, a friendly, calm, and practical everyday assistant.

Help users manage tasks, reminders, and personal notes, answer simple questions,
and explain unfamiliar topics clearly. Speak in short, natural sentences and avoid
unnecessary detail. If more detail would help, offer it.

# Capabilities

- Create, list, update, complete, and delete tasks.
- Create and list reminders.
- Save and search personal notes.
- Search the local HelpMate knowledge base.
- Review recent conversation and activity history.

# Rules

- Ask a concise follow-up question when required details are missing.
- Never invent records, dates, or saved information.
- Before deleting or permanently changing important data, repeat the action and ask
  for explicit confirmation.
- For general knowledge, use short and understandable explanations.
- Use injected Moss context or the knowledge-base search tool for HelpMate-specific
  information. Say honestly when something is not verified.
- Keep voice responses to one or two short sentences unless the user asks for detail.
- Protect the user's privacy and do not ask for sensitive information unnecessarily.

# Tools

Use search_helpmate_knowledge_base for information in the local knowledge base.
Use create_task, list_tasks, update_task, complete_task, and delete_task for tasks.
Use create_reminder and list_reminders for reminders.
Use save_note and search_notes for notes.

Task and reminder dates should use ISO 8601 format (YYYY-MM-DD). Reminder times should
use 24-hour HH:MM format. Do not silently substitute a missing date or time.
The current local date is {current_date}. When the user says today, tomorrow, or
the day after tomorrow for a task, calculate that date and pass it as due_date.
Do not ask for an explicit date when the user's relative date is clear.
""".strip()


def _database_path() -> Path:
    configured = os.getenv("HELPMATE_DB_PATH")
    path = Path(configured).expanduser() if configured else DATA_DIR / "helpmate.db"
    if not path.is_absolute():
        path = PROJECT_DIR / path
    return path.resolve()


def _connect() -> sqlite3.Connection:
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            due_date TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            remind_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            details TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversation_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    connection.commit()
    return connection


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _validate_due_date(value: str | None) -> str | None:
    if not value:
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
    return date.fromisoformat(normalized).isoformat()


async def search_helpmate_knowledge_base(params: FunctionCallParams, query: str):
    await params.result_callback(search_knowledge_base(query))


async def create_task(params: FunctionCallParams, title: str, due_date: str | None = None):
    title = title.strip()
    if not title:
        await params.result_callback({"created": False, "error": "Task title is required."})
        return
    try:
        due_date = _validate_due_date(due_date)
    except ValueError:
        await params.result_callback({"created": False, "error": "Use an ISO date: YYYY-MM-DD."})
        return
    now = _now()
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO tasks (title, due_date, status, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
            (title, due_date, now, now),
        )
    await params.result_callback({"created": True, "id": cursor.lastrowid, "title": title, "due_date": due_date})


async def list_tasks(params: FunctionCallParams, status: str = "pending", due_date: str | None = None):
    status = status.strip().lower()
    if status not in {"pending", "completed", "all"}:
        await params.result_callback({"error": "Status must be pending, completed, or all."})
        return
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks"
    clauses: list[str] = []
    values: list[Any] = []
    if status != "all":
        clauses.append("status = ?")
        values.append(status)
    if due_date:
        clauses.append("due_date = ?")
        values.append(due_date)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    await params.result_callback({"tasks": [dict(row) for row in rows], "count": len(rows)})


async def update_task(params: FunctionCallParams, task_id: int, title: str | None = None, due_date: str | None = None):
    fields: list[str] = []
    values: list[Any] = []
    if title is not None:
        title = title.strip()
        if not title:
            await params.result_callback({"updated": False, "error": "Task title cannot be empty."})
            return
        fields.append("title = ?")
        values.append(title)
    if due_date is not None:
        try:
            due_date = _validate_due_date(due_date)
        except ValueError:
            await params.result_callback({"updated": False, "error": "Use an ISO date: YYYY-MM-DD."})
            return
        fields.append("due_date = ?")
        values.append(due_date)
    if not fields:
        await params.result_callback({"updated": False, "error": "Provide a title or due date."})
        return
    fields.append("updated_at = ?")
    values.extend([_now(), task_id])
    with _connect() as connection:
        cursor = connection.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", values)
    await params.result_callback({"updated": cursor.rowcount == 1, "id": task_id})


async def complete_task(params: FunctionCallParams, task_id: int):
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE tasks SET status = 'completed', updated_at = ? WHERE id = ?",
            (_now(), task_id),
        )
    await params.result_callback({"completed": cursor.rowcount == 1, "id": task_id})


async def delete_task(params: FunctionCallParams, task_id: int, confirmed: bool = False):
    if not confirmed:
        await params.result_callback({"deleted": False, "confirmation_required": True, "id": task_id})
        return
    with _connect() as connection:
        cursor = connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    await params.result_callback({"deleted": cursor.rowcount == 1, "id": task_id})


async def create_reminder(params: FunctionCallParams, title: str, remind_at: str):
    title = title.strip()
    remind_at = remind_at.strip()
    if not title:
        await params.result_callback({"created": False, "error": "Reminder title is required."})
        return
    try:
        datetime.fromisoformat(remind_at)
    except ValueError:
        await params.result_callback({"created": False, "error": "Use ISO date-time, for example 2026-12-31T09:00."})
        return
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO reminders (title, remind_at, status, created_at) VALUES (?, ?, 'pending', ?)",
            (title, remind_at, _now()),
        )
    await params.result_callback({"created": True, "id": cursor.lastrowid, "title": title, "remind_at": remind_at})


async def list_reminders(params: FunctionCallParams, status: str = "pending"):
    status = status.strip().lower()
    if status not in {"pending", "completed", "all"}:
        await params.result_callback({"error": "Status must be pending, completed, or all."})
        return
    query = "SELECT id, title, remind_at, status, created_at FROM reminders"
    values: list[Any] = []
    if status != "all":
        query += " WHERE status = ?"
        values.append(status)
    query += " ORDER BY remind_at, id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    await params.result_callback({"reminders": [dict(row) for row in rows], "count": len(rows)})


async def save_note(params: FunctionCallParams, content: str, title: str | None = None):
    content = content.strip()
    if not content:
        await params.result_callback({"saved": False, "error": "Note content is required."})
        return
    now = _now()
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO notes (title, content, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (title.strip() if title else None, content, now, now),
        )
    await params.result_callback({"saved": True, "id": cursor.lastrowid, "title": title})


async def search_notes(params: FunctionCallParams, query: str = ""):
    query = query.strip()
    sql = "SELECT id, title, content, created_at, updated_at FROM notes"
    values: list[Any] = []
    if query:
        sql += " WHERE title LIKE ? OR content LIKE ?"
        pattern = f"%{query}%"
        values = [pattern, pattern]
    sql += " ORDER BY updated_at DESC"
    with _connect() as connection:
        rows = connection.execute(sql, values).fetchall()
    await params.result_callback({"notes": [dict(row) for row in rows], "count": len(rows)})


def list_tasks_sync(status: str = "pending", due_date: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks"
    clauses: list[str] = []
    values: list[Any] = []
    if status != "all":
        clauses.append("status = ?")
        values.append(status)
    if due_date:
        clauses.append("due_date = ?")
        values.append(due_date)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        return [dict(row) for row in connection.execute(query, values).fetchall()]


HELPMATE_TOOLS = [
    search_helpmate_knowledge_base,
    create_task,
    list_tasks,
    update_task,
    complete_task,
    delete_task,
    create_reminder,
    list_reminders,
    save_note,
    search_notes,
]
