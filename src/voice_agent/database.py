"""PostgreSQL-only SQLAlchemy database configuration."""

from __future__ import annotations

import os
import re
from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import load_local_environment

load_local_environment()


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required. PostgreSQL is the only supported database.")
    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(url)
    except Exception as exc:
        raise RuntimeError("DATABASE_URL must be a valid PostgreSQL psycopg URL.") from exc
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    elif parsed.drivername != "postgresql+psycopg":
        raise RuntimeError("DATABASE_URL must use the PostgreSQL psycopg 3 driver.")
    return parsed.render_as_string(hide_password=False)


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
_engine_url: str | None = None
_engine_schema: str | None = None


def reset_database() -> None:
    """Reset only in-process database state, used by tests and process restarts."""
    global _engine, _session_factory, _engine_url, _engine_schema
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
    _engine_url = None
    _engine_schema = None


def get_engine() -> Engine:
    global _engine, _session_factory, _engine_url, _engine_schema
    url = _database_url()
    schema = os.getenv("HELPMATE_TEST_SCHEMA", "").strip()
    if _engine is not None and _engine_url == url and _engine_schema == schema:
        return _engine
    if _engine is not None:
        _engine.dispose()

    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_timeout=10,
        pool_recycle=1800,
        connect_args={"connect_timeout": 5},
    )
    if schema:
        if not re.fullmatch(r"helpmate_test_[0-9a-f]{32}", schema):
            raise RuntimeError("HELPMATE_TEST_SCHEMA is not an isolated test schema.")

        @event.listens_for(engine, "connect")
        def set_search_path(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute("SELECT current_database(), current_user, current_schema()")
            database, role, active_schema = cursor.fetchone()
            cursor.close()
            dbapi_connection.commit()
            if (
                database != "helpmate_db"
                or role != "helpmate_app"
                or active_schema != schema
            ):
                raise RuntimeError("Isolated PostgreSQL test target verification failed.")

    _engine = engine
    _engine_url = url
    _engine_schema = schema
    _session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine


def get_session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _session_factory is not None
    return _session_factory


def get_db() -> Generator[Session, None, None]:
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
