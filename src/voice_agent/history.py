"""Activity-history persistence used by FastAPI."""

from __future__ import annotations

from datetime import datetime

from .database import _connect


def add_history(
    user_id: int,
    kind: str,
    title: str,
    details: str | None = None,
) -> dict[str, object]:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT INTO history (kind, title, details, created_at, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (kind, title, details, now, user_id),
        )
    return {
        "id": cursor.lastrowid,
        "kind": kind,
        "title": title,
        "details": details,
        "created_at": now,
    }


def list_history(user_id: int, limit: int = 100) -> list[dict[str, object]]:
    with _connect() as connection:
        rows = connection.execute(
            "SELECT id, kind, title, details, created_at FROM history "
            "WHERE user_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
    return [dict(row) for row in rows]
