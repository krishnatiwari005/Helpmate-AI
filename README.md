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
- `src/voice_agent/database.py`: SQLite persistence used by FastAPI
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
HELPMATE_DB_PATH=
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
```

Do not commit `.env` or `.env.local`.
Relative `HELPMATE_DB_PATH` values are resolved from the project directory, so
starting the backend from a different terminal location still uses the same database.
Set the same strong `HELPMATE_SERVICE_TOKEN` for the FastAPI and Pipecat processes.
Pipecat sends it in the `X-Helpmate-Service-Token` header to protected `/internal`
routes and sends the short-lived voice-session credential in
`X-Helpmate-Session-Token`.
Do not add this token to frontend configuration or browser code. Internal service
calls must use HTTPS outside local development. This token is service-to-service
authentication, not end-user authentication.

Use a strong server-only `HELPMATE_JWT_SECRET`. Access tokens are held in frontend
memory and refresh tokens are stored only as cryptographic hashes in SQLite and
returned to the browser in an HttpOnly cookie.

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
