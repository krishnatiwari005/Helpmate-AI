"""Small FastAPI service for the HelpMate dashboard."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from openai import AsyncOpenAI
from pydantic import BaseModel

from src.voice_agent.config import load_local_environment
from src.voice_agent.history import add_history, list_history
from src.voice_agent.knowledge_base import search_knowledge_base
from src.voice_agent.tools import _connect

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


class ReminderInput(BaseModel):
    title: str
    remind_at: str


class NoteInput(BaseModel):
    title: str | None = None
    content: str


class ChatInput(BaseModel):
    message: str


@app.get("/api/health")
def health():
    return {"status": "ok", "assistant": "HelpMate AI"}


@app.get("/api/tasks")
def get_tasks(status: Literal["pending", "completed", "all"] = "all"):
    query = "SELECT id, title, due_date, status, created_at, updated_at FROM tasks"
    values: tuple[object, ...] = ()
    if status != "all":
        query += " WHERE status = ?"
        values = (status,)
    query += " ORDER BY COALESCE(due_date, '9999-12-31'), id"
    with _connect() as connection:
        rows = connection.execute(query, values).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskInput):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    if payload.due_date:
        try:
            datetime.strptime(payload.due_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "due_date must use YYYY-MM-DD.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO tasks (title, due_date, status, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
            (title, payload.due_date, now, now),
        )
    add_history("task", f"Created task: {title}")
    return {"id": cursor.lastrowid, "title": title, "due_date": payload.due_date, "status": "pending"}


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskInput):
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "Task title is required.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE tasks SET title = ?, due_date = ?, updated_at = ? WHERE id = ?",
            (title, payload.due_date, now, task_id),
        )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Task not found.")
    add_history("task", f"Updated task: {title}")
    return {"id": task_id, "title": title, "due_date": payload.due_date}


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
    try:
        datetime.fromisoformat(payload.remind_at)
    except ValueError:
        raise HTTPException(400, "remind_at must be ISO date-time.")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO reminders (title, remind_at, status, created_at) VALUES (?, ?, 'pending', ?)",
            (title, payload.remind_at, now),
        )
    add_history("reminder", f"Created reminder: {title}")
    return {"id": cursor.lastrowid, "title": title, "remind_at": payload.remind_at, "status": "pending"}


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
