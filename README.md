# HelpMate AI - Your Everyday Voice Assistant

HelpMate AI is a friendly personal assistant for everyday questions, task planning,
reminders, notes, and local knowledge. It preserves the existing Pipecat STT/LLM/TTS
voice pipeline with a modern HelpMate AI personal-assistant experience.

## Features

- Voice conversation through the Pipecat WebSocket runner, including the registered assistant tools
- Dashboard voice conversations stay connected until the user ends the call
- Text messages sent through the same Pipecat pipeline and tool context
- Create, edit, complete, and delete tasks
- Interpret relative task and reminder dates such as "tomorrow"
- Create, list, update, complete, and delete reminders
- Save, search, edit, and delete notes
- Local Markdown knowledge search
- Optional MOSS semantic retrieval
- Persistent task, reminder, and note data with activity history; assistant chat resets on refresh

## Architecture

- `main.py`: Pipecat runner entry point and dashboard API command
- `src/voice_agent/agent.py`: voice pipeline and LLM context
- `src/voice_agent/tools.py`: Pipecat tool definitions and FastAPI HTTP client
- `src/voice_agent/database.py`: PostgreSQL engine and request-scoped SQLAlchemy sessions for FastAPI
- `src/voice_agent/db_models.py`: SQLAlchemy ORM metadata for application tables
- `alembic/`: versioned PostgreSQL schema migrations
- `src/voice_agent/history.py`: activity history
- `src/voice_agent/knowledge_base.py`: local Markdown search
- `src/voice_agent/moss_index.py`: MOSS index creation and refresh
- `api.py`: FastAPI endpoints for dashboard and protected Pipecat operations
- `frontend/`: React, TypeScript, Vite, and Tailwind dashboard

## Installation

Windows PowerShell:

```powershell
cd C:\Users\Lenovo\Desktop\ai_voice_agent
uv sync --active
cd frontend
npm install
```

## Environment

Use the project `.env` file only. Required for voice:

```text
GROQ_API_KEY=
OPENROUTER_API_KEY=
GROQ_STT_MODEL=whisper-large-v3-turbo
GROQ_TTS_MODEL=canopylabs/orpheus-v1-english
GROQ_TTS_VOICE=austin
OPENROUTER_LLM_MODEL=openrouter/free
```

Optional HelpMate settings:

```text
DATABASE_URL=postgresql+psycopg://user:password@127.0.0.1:5432/helpmate_db
HELPMATE_KNOWLEDGE_BASE_DIR=
HELPMATE_API_BASE_URL=http://127.0.0.1:8000
HELPMATE_SERVICE_TOKEN=
HELPMATE_JWT_SECRET=
HELPMATE_ACCESS_TOKEN_EXPIRE_MINUTES=15
HELPMATE_REFRESH_TOKEN_EXPIRE_DAYS=7
HELPMATE_COOKIE_SECURE=false
HELPMATE_COOKIE_SAMESITE=lax
HELPMATE_COOKIE_DOMAIN=
HELPMATE_CSRF_COOKIE_NAME=helpmate_csrf
HELPMATE_CSRF_HEADER_NAME=X-CSRF-Token
HELPMATE_FRONTEND_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
MOSS_PROJECT_ID=
MOSS_PROJECT_KEY=
MOSS_INDEX_NAME=helpmate-ai-knowledge
MOSS_MODEL_ID=moss-minilm
MOSS_TOP_K=5
MOSS_ALPHA=0.8
HELPMATE_LOGIN_RATE_LIMIT=10
HELPMATE_REGISTER_RATE_LIMIT=5
HELPMATE_REFRESH_RATE_LIMIT=20
HELPMATE_VERIFY_REQUEST_RATE_LIMIT=5
HELPMATE_VERIFY_CONFIRM_RATE_LIMIT=10
HELPMATE_RECOVERY_REQUEST_RATE_LIMIT=5
HELPMATE_RECOVERY_CONFIRM_RATE_LIMIT=10
```

Do not commit `.env` or `.env.local`.
Set `DATABASE_URL` to the PostgreSQL connection URL. SQLite is not supported and
there is no SQLite fallback.
FastAPI is the only owner of application database operations. SQLAlchemy 2.x
uses the psycopg 3 driver; Pipecat tools send authenticated HTTP requests to
FastAPI instead of opening database connections. Keep `DATABASE_URL` in the
server environment or local `.env`; process environment values take precedence
over local `.env` defaults.
Set the same strong `HELPMATE_SERVICE_TOKEN` for the FastAPI and Pipecat processes.
Pipecat sends it in the `X-Helpmate-Service-Token` header to protected `/internal`
routes and sends the short-lived voice-session credential in
`X-Helpmate-Session-Token`.
Do not add this token to frontend configuration or browser code. Internal service
calls must use HTTPS outside local development. This token is service-to-service
authentication, not end-user authentication.

Use a strong server-only `HELPMATE_JWT_SECRET`. Access tokens are held in frontend
memory and refresh tokens are stored only as cryptographic hashes in PostgreSQL
and returned to the browser in an HttpOnly cookie.

Production deployments should set `HELPMATE_COOKIE_SECURE=true` and
`HELPMATE_FRONTEND_ORIGINS` to the exact frontend origin(s). Use
`HELPMATE_COOKIE_SAMESITE=lax` for same-site frontend/API domains,
`strict` for stricter same-site protection, or `none` for explicitly cross-site
domains. `none` requires Secure cookies. `HELPMATE_COOKIE_DOMAIN` is optional;
leave it empty to use the API host. Refresh and logout require the readable
CSRF cookie and matching `X-CSRF-Token` header.

Logout increments the user's access-session version. That invalidates previously
issued access JWTs immediately without storing plaintext tokens or querying a
revocation table per request. It also revokes all refresh tokens for the user.
The trade-off is that logout logs out every device for that account.

Authentication rate limits are in-process and are not shared across multiple
application instances. Use a shared limiter or reverse-proxy limit in
multi-instance production. Verification and recovery tokens are stored as
SHA-256 hashes and expire after 24 hours and 30 minutes respectively. The
application currently has no email-provider integration, so raw tokens are
not delivered or logged; an SMTP/provider adapter must be added for
verification and recovery email delivery.

## PostgreSQL setup

PostgreSQL 18 or a compatible PostgreSQL server is required. The application
uses the existing `helpmate_db` database and `helpmate_app` role. Set
`DATABASE_URL` in `.env` using the `postgresql+psycopg` or `postgresql` scheme.
Do not commit the URL or credentials.

### Local Windows setup

Install PostgreSQL for Windows using the official PostgreSQL installer and keep
the service running. In SQL Shell (`psql`), create a dedicated role and database
for the application:

```sql
CREATE ROLE helpmate_app LOGIN;
\password helpmate_app
CREATE DATABASE helpmate_db OWNER helpmate_app;
```

Enter the role password at the interactive prompt. Put the URL in the ignored
project `.env` file, URL-encoding any reserved characters in the password:

```text
DATABASE_URL=postgresql+psycopg://helpmate_app:<url-encoded-password>@127.0.0.1:5432/helpmate_db
```

The application accepts `postgresql+psycopg` URLs and normalizes the plain
`postgresql` scheme to psycopg 3. Other drivers are rejected.

Apply the fresh initial schema:

```powershell
uv sync --active
alembic upgrade head
```

For a future migration:

```powershell
alembic revision --autogenerate -m "describe change"
alembic upgrade head
```

The application does not run migrations automatically and does not use
`create_all()`.

### Testing

Run database-independent tests and checks from the project root:

```powershell
python -m unittest tests.test_database_config
python -m compileall -q api.py main.py src alembic tests
python -m pip check
```

The existing `helpmate_db` database is the only PostgreSQL database used by the
application and automated PostgreSQL tests. Each integration test run creates a
uniquely named schema owned by `helpmate_app`, applies Alembic migrations with
that schema as the connection search path, and removes only that schema during
cleanup. Test setup verifies the connected database, role, schema, and schema
owner before database operations. It aborts if any check fails. Automated tests
never reset or migrate the public application schema.

Run the suite with the normal application `DATABASE_URL` configured for
`helpmate_app` at `127.0.0.1:5432` and database `helpmate_db`:

```powershell
python -m unittest discover -s tests
```

The test role needs permission to create schemas in `helpmate_db`. The
in-memory rate limiter is process-local and does not share counters between
application instances.

## Run

Voice agent:

```powershell
python main.py
```

Dashboard API:

```powershell
python main.py api
```

Start the API before the voice agent. The API owns all task, reminder, note, and
activity-history database operations. Pipecat tool calls use
`HELPMATE_API_BASE_URL` (default `http://127.0.0.1:8000`) and require
`HELPMATE_SERVICE_TOKEN`. Each Pipecat bot session owns its authenticated HTTP
client, which is closed when that session's pipeline exits.

Dashboard:

```powershell
cd frontend
npm run dev
```

Open `http://localhost:5173`.

## MOSS index

The configured index should be `helpmate-ai-knowledge`. Only run the migration after
backing up the old project index and verifying MOSS SDK support:

```powershell
python main.py moss-index
```

The command uploads or diff-syncs the Markdown documents under
`data/knowledge_base/`. It does not delete unrelated MOSS indexes.

## CLI

```powershell
python main.py history
```

The history CLI reads from the running FastAPI service; start the API first.
