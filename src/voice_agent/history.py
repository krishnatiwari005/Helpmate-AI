"""Activity-history persistence used by FastAPI."""

from __future__ import annotations

from datetime import datetime

from .database import _connect


def add_history(kind: str, title: str, details: str | None = None) -> dict[str, object]:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO history (kind, title, details, created_at) VALUES (?, ?, ?, ?)",
            (kind, title, details, now),
        )
    return {"id": cursor.lastrowid, "kind": kind, "title": title, "details": details, "created_at": now}


def list_history(limit: int = 100) -> list[dict[str, object]]:
    with _connect() as connection:
        rows = connection.execute(
            "SELECT id, kind, title, details, created_at FROM history "
            "ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        ).fetchall()
    return [dict(row) for row in rows]
