from __future__ import annotations

import os
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from src.voice_agent.config import load_local_environment
from src.voice_agent.db_models import Base

load_local_environment()

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required.")
    try:
        parsed = make_url(url)
    except Exception as exc:
        raise RuntimeError("DATABASE_URL must be a valid PostgreSQL psycopg URL.") from exc
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    elif parsed.drivername != "postgresql+psycopg":
        raise RuntimeError("DATABASE_URL must use the PostgreSQL psycopg 3 driver.")
    return parsed.render_as_string(hide_password=False)


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), pool_pre_ping=True)
    schema = os.getenv("HELPMATE_TEST_SCHEMA", "").strip()
    if schema:
        if not re.fullmatch(r"helpmate_test_[0-9a-f]{32}", schema):
            raise RuntimeError("HELPMATE_TEST_SCHEMA is not an isolated test schema.")

        @event.listens_for(engine, "connect")
        def set_search_path(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.close()
            dbapi_connection.commit()

    with engine.connect() as connection:
        if schema:
            database, role, active_schema = connection.execute(
                text("SELECT current_database(), current_user, current_schema()")
            ).one()
            if (
                database != "helpmate_db"
                or role != "helpmate_app"
                or active_schema != schema
            ):
                raise RuntimeError("Isolated Alembic target verification failed.")
            # SQLAlchemy resolves its default schema during dialect setup, before
            # the per-connection search_path listener runs. Keep Alembic's
            # schema-less operations anchored to the verified isolated schema.
            connection.dialect.default_schema_name = schema
            # End the read-only verification transaction so Alembic owns and
            # commits the migration transaction on this connection.
            connection.rollback()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema=schema or None,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
