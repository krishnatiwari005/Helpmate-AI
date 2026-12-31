# HelpMate AI

### Your everyday voice assistant

HelpMate AI is a voice-first personal assistant with a React dashboard, a real-time Pipecat voice pipeline, and a FastAPI backend. It brings natural-language task, reminder, and note management together with local knowledge search and user-scoped PostgreSQL persistence.

![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/UI-React-20232A?logo=react&logoColor=61DAFB)
![TypeScript](https://img.shields.io/badge/Language-TypeScript-3178C6?logo=typescript&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Pipecat](https://img.shields.io/badge/Voice-Pipecat-5B5BD6)

## Project overview

HelpMate AI addresses the gap between conversational assistants and everyday personal organization. Users can ask questions, speak naturally, or send text through the assistant interface, then manage tasks, reminders, and notes from the same authenticated dashboard.

Voice conversations run through a Pipecat pipeline. Text prompts in the assistant can use that same session and tool context; the FastAPI service also exposes a text-chat endpoint that enriches prompts with local knowledge-base results. The dashboard keeps the current conversation transcript in session state. Its persistent History view records task, reminder, and note activity rather than durable chat transcripts.

## Key features

- Real-time voice conversations with speech recognition, LLM responses, and synthesized speech.
- Text interaction through the assistant session and a FastAPI text-chat endpoint.
- Natural-language task creation, listing, updates, completion, and deletion.
- Reminder creation, listing, updates, completion, and deletion, including relative date handling.
- Personal notes with create, search, update, and delete operations.
- User-scoped activity history for task, reminder, and note changes.
- Account registration and login with authenticated, user-isolated data access.
- PostgreSQL persistence for users, authentication tokens, voice sessions, tasks, reminders, notes, and activity history.
- Knowledge-based answers from local Markdown content, with optional MOSS semantic retrieval in the voice pipeline.

## System architecture

```mermaid
flowchart LR
    subgraph Frontend[Frontend]
        Browser[React dashboard<br/>Vite · TypeScript]
    end

    subgraph Backend[FastAPI backend]
        API[REST API<br/>Authentication · authorization<br/>Dashboard and internal routes]
        ORM[SQLAlchemy 2.x<br/>Sessions and ORM models]
        KB[Local Markdown<br/>knowledge base]
    end

    subgraph Voice[Voice processing]
        Runner[Pipecat runner<br/>WebSocket transport]
        STT[Groq Whisper<br/>Speech to Text]
        Retrieval[Optional MOSS<br/>semantic retrieval]
        LLM[OpenRouter<br/>LLM and tool calling]
        TTS[Groq Orpheus<br/>Text to Speech]
    end

    subgraph Storage[Persistent storage]
        PG[(PostgreSQL)]
        Alembic[Alembic<br/>schema migrations]
    end

    Browser -->|Authenticated dashboard REST| API
    Browser -->|Create and bind voice session| API
    Browser <-->|Audio and text over WebSocket| Runner
    Runner --> STT
    STT --> Retrieval
    Retrieval --> LLM
    STT --> LLM
    LLM --> TTS
    TTS --> Runner
    LLM -->|Tool calls| Runner
    Runner -->|Authenticated HTTP<br/>service and voice-session credentials| API
    API -->|Text-chat request| LLM
    API --> KB
    Runner -->|Knowledge search tool| KB
    API --> ORM
    ORM --> PG
    Alembic -->|Versioned schema changes| PG
```

Pipecat has no database connection. It calls FastAPI internal endpoints for application data, and FastAPI is the sole owner of application database operations.

## Architecture explanation

### Frontend

The React dashboard is built with Vite and TypeScript. It handles account screens, task and reminder views, notes, activity history, and the assistant interface. It calls FastAPI for authentication and application data. For voice, it obtains and binds a scoped voice session through FastAPI, then connects to the Pipecat runner over WebSocket.

### FastAPI backend

FastAPI provides the dashboard REST API, text-chat route, and protected internal routes used by Pipecat tools. It validates user access and voice-session scope, applies user ownership filters to data operations, and owns SQLAlchemy sessions and transactions.

### Voice and AI processing

Pipecat runs the real-time pipeline and tool context. Groq Whisper transcribes spoken input, OpenRouter produces LLM responses and tool calls, and Groq Orpheus synthesizes speech. The pipeline can insert MOSS retrieval when configured, and the assistant also has a local knowledge search tool. Pipecat tools use an authenticated HTTP client scoped to one voice session and call FastAPI rather than accessing the database.

### Database

SQLAlchemy models and sessions represent PostgreSQL application data. Alembic manages versioned schema changes. PostgreSQL stores users, hashed authentication tokens, voice sessions, tasks, reminders, notes, and activity history. The Alembic schema also defines `conversation_messages`, but the current assistant transcript remains session state and is not persisted by the UI. The History view is activity history.

## Technology stack

| Group | Technologies | Role |
|---|---|---|
| Frontend | React, TypeScript, Vite | Dashboard, authentication screens, assistant UI, and WebSocket client |
| Backend | Python, FastAPI, Pydantic, HTTPX | REST endpoints, request validation, internal service APIs, and HTTP clients |
| AI and LLM | OpenRouter, MOSS | LLM inference and optional semantic retrieval |
| Voice processing | Pipecat, Groq Whisper, Groq Orpheus, Silero VAD | Real-time pipeline, STT, TTS, and turn detection |
| Database | PostgreSQL, SQLAlchemy 2.x, psycopg 3, Alembic | Persistent storage, ORM access, PostgreSQL connectivity, and migrations |
| Authentication and security | PyJWT, Argon2, CSRF tokens, secure cookie controls | Signed access tokens, password hashing, refresh-session protection, and request safeguards |
| Tools and libraries | `httpx`, `python-dotenv`, `email-validator`, Pipecat client packages | Service communication, local configuration loading, email validation, and browser voice transport |

## Project structure

```text
.
├── api.py                           # FastAPI app, REST routes, auth, and internal APIs
├── main.py                          # API, Pipecat runner, and utility entry point
├── alembic.ini                      # Alembic configuration
├── alembic/
│   ├── env.py                       # Environment-driven migration context
│   └── versions/
│       └── 20261231_0001_initial_postgresql_schema.py
├── src/voice_agent/
│   ├── agent.py                     # Pipecat voice and text session pipeline
│   ├── auth.py                      # Authentication and voice-session logic
│   ├── database.py                  # PostgreSQL engine and SQLAlchemy sessions
│   ├── db_models.py                 # PostgreSQL ORM models
│   ├── history.py                   # Persistent activity history
│   ├── tools.py                     # Assistant tools and per-session FastAPI client
│   ├── groq.py                      # Groq Whisper and Orpheus services
│   ├── openrouter.py                # OpenRouter LLM service
│   ├── pipeline.py                  # Pipecat transport and pipeline helpers
│   ├── knowledge_base.py            # Local Markdown search
│   ├── moss.py                      # Optional MOSS retrieval integration
│   └── moss_index.py                # MOSS index utility
├── frontend/
│   └── src/
│       ├── App.tsx                  # Dashboard and assistant UI
│       ├── auth.tsx                 # Browser authentication client and state
│       └── index.css                # Dashboard styles
└── tests/
    ├── test_auth_isolation.py       # Auth, rate-limit, and PostgreSQL isolation tests
    ├── test_internal_api.py         # FastAPI and Pipecat tool integration tests
    ├── test_database_config.py      # Database URL and configuration tests
    └── postgres_test_utils.py       # Isolated PostgreSQL test-schema lifecycle
```

## Engineering highlights

- **Centralized persistence boundary:** FastAPI owns database connections and CRUD. Pipecat tools communicate with authenticated internal HTTP routes.
- **Per-session voice isolation:** Each Pipecat session has its own authenticated HTTP client and context, which are closed with the pipeline.
- **User-scoped records:** Application queries include the authenticated user identity, and relational ownership is enforced with PostgreSQL foreign keys.
- **Layered session authentication:** Signed JWT access tokens are paired with hashed refresh tokens, rotation, revocation, CSRF checks, and scoped voice-session credentials.
- **Password protection:** Passwords are hashed with Argon2. Verification and recovery tokens are stored as hashes.
- **PostgreSQL-first persistence:** SQLAlchemy 2.x uses psycopg 3; there is no SQLite application fallback.
- **Versioned schema:** Alembic owns PostgreSQL schema migrations instead of application-startup table creation.
- **Transactional activity records:** Successful task, reminder, and note mutations write their corresponding activity entry in the same SQLAlchemy transaction.

## Future scope

Potential improvements, separate from current functionality:

- Add an email-provider integration to deliver verification and account-recovery links.
- Add durable conversation transcript storage with explicit retention and privacy controls.
- Move rate-limit state to a shared backend for multi-process deployments.
- Expand retrieval evaluation and observability for voice latency and knowledge quality.
- Add further user-facing controls for managing active sessions and account security.
