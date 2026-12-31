from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url


PROJECT_DIR = Path(__file__).resolve().parent.parent
_TEST_SCHEMA_PATTERN = re.compile(r"helpmate_test_[0-9a-f]{32}\Z")
_CREATED_SCHEMAS: set[str] = set()


def _application_database_url() -> URL:
    raw_url = os.getenv("DATABASE_URL", "").strip()
    if not raw_url:
        raise RuntimeError("DATABASE_URL is required for PostgreSQL integration tests.")
    try:
        url = make_url(raw_url)
    except Exception as exc:
        raise RuntimeError("DATABASE_URL is not a valid PostgreSQL URL.") from exc
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    if (
        url.drivername != "postgresql+psycopg"
        or url.database != "helpmate_db"
        or url.username != "helpmate_app"
        or url.host != "127.0.0.1"
        or url.port != 5432
    ):
        raise RuntimeError(
            "PostgreSQL integration tests require helpmate_app on 127.0.0.1:5432/helpmate_db."
        )
    return url


def _verify_connection(connection, expected_schema: str | None = None) -> None:
    database, role, schema = connection.execute(
        text("SELECT current_database(), current_user, current_schema()")
    ).one()
    if database != "helpmate_db" or role != "helpmate_app":
        raise RuntimeError("PostgreSQL database or role verification failed; operation aborted.")
    if expected_schema is not None and schema != expected_schema:
        raise RuntimeError("PostgreSQL isolated-schema verification failed; operation aborted.")


def database_url_for_schema(schema: str) -> str:
    if not _TEST_SCHEMA_PATTERN.fullmatch(schema):
        raise RuntimeError("Refusing to configure an invalid isolated test schema.")
    url = _application_database_url()
    return url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )


def create_temp_schema() -> str:
    schema = "helpmate_test_" + uuid.uuid4().hex
    url = _application_database_url()
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as connection:
            _verify_connection(connection, "public")
            exists = connection.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :schema)"),
                {"schema": schema},
            ).scalar_one()
            if exists:
                raise RuntimeError("Generated test schema already exists; operation aborted.")
            connection.execute(text(f'CREATE SCHEMA "{schema}" AUTHORIZATION helpmate_app'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            _verify_connection(connection, schema)
        _CREATED_SCHEMAS.add(schema)
    except Exception:
        engine.dispose()
        raise
    engine.dispose()

    environment = os.environ.copy()
    environment["HELPMATE_TEST_SCHEMA"] = schema
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=PROJECT_DIR,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
        verify_schema = create_engine(
            url.update_query_dict({"options": f"-csearch_path={schema}"}),
            pool_pre_ping=True,
            connect_args={"connect_timeout": 5},
        )
        try:
            with verify_schema.connect() as connection:
                _verify_connection(connection, schema)
                migration_table = connection.execute(
                    text("SELECT to_regclass(:table_name)"),
                    {"table_name": f"{schema}.alembic_version"},
                ).scalar_one()
                if migration_table is None:
                    raise RuntimeError("Alembic version table is missing from the isolated schema.")
                required_tables = {
                    "users",
                    "refresh_tokens",
                    "voice_sessions",
                    "email_verification_tokens",
                    "account_recovery_tokens",
                    "tasks",
                    "reminders",
                    "notes",
                    "history",
                    "conversation_messages",
                }
                found_tables = set(
                    connection.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = :schema"),
                        {"schema": schema},
                    ).scalars()
                )
                if not required_tables.issubset(found_tables):
                    raise RuntimeError("Isolated PostgreSQL schema migration is incomplete.")
        finally:
            verify_schema.dispose()
    except Exception:
        drop_temp_schema(schema)
        raise RuntimeError("Isolated PostgreSQL schema setup failed; details suppressed.") from None
    return schema


def drop_temp_schema(schema: str) -> None:
    if schema not in _CREATED_SCHEMAS or not _TEST_SCHEMA_PATTERN.fullmatch(schema):
        raise RuntimeError("Refusing to drop a schema not created by this test process.")
    url = _application_database_url()
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as connection:
            _verify_connection(connection, "public")
            owner = connection.execute(
                text(
                    "SELECT pg_get_userbyid(nspowner) FROM pg_namespace "
                    "WHERE nspname = :schema"
                ),
                {"schema": schema},
            ).scalar_one_or_none()
            if owner != "helpmate_app":
                raise RuntimeError("Isolated schema ownership verification failed; cleanup aborted.")
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        _CREATED_SCHEMAS.remove(schema)
    finally:
        engine.dispose()
