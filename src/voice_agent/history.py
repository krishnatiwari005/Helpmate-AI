"""Activity-history persistence used by FastAPI."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db_models import History


def add_history(
    db: Session,
    user_id: int,
    kind: str,
    title: str,
    details: str | None = None,
) -> dict[str, object]:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    entry = History(
        kind=kind,
        title=title,
        details=details,
        created_at=datetime.fromisoformat(now),
        user_id=user_id,
    )
    db.add(entry)
    db.flush()
    db.refresh(entry)
    return {
        "id": entry.id,
        "kind": kind,
        "title": title,
        "details": details,
        "created_at": entry.created_at.isoformat(timespec="seconds"),
    }


def list_history(db: Session, user_id: int, limit: int = 100) -> list[dict[str, object]]:
    rows = db.execute(
        select(History)
        .where(History.user_id == user_id)
        .order_by(History.created_at.desc())
        .limit(max(1, min(limit, 500)))
    ).scalars().all()
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "title": row.title,
            "details": row.details,
            "created_at": row.created_at.isoformat(timespec="seconds"),
        }
        for row in rows
    ]
