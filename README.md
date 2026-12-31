# HelpMate AI

### Your everyday voice assistant

## Project overview

HelpMate AI is a voice-first personal assistant with a React dashboard and a real-time Pipecat voice pipeline. Users can speak or send text, ask questions grounded in local knowledge, and manage tasks, reminders, and personal notes. The authenticated FastAPI backend provides user-scoped APIs and stores application data in PostgreSQL. The dashboard displays an in-session assistant transcript and a persistent activity history for task, reminder, and note changes.

## Architecture

```mermaid
flowchart LR
    Browser[React, Vite, TypeScript dashboard]
    API[FastAPI REST APIs<br/>Authentication and authorization]
    Runner[Pipecat runner<br/>WebSocket transport]
    STT[Groq Whisper STT]
    LLM[OpenRouter LLM]
    TTS[Groq Orpheus TTS]
    Tools[Pipecat tool handlers<br/>Per-session authenticated HTTP client]
    KB[Local Markdown knowledge<br/>Optional MOSS retrieval]
    ORM[SQLAlchemy 2.x<br/>PostgreSQL sessions and models]
    DB[(PostgreSQL)]
    Alembic[Alembic migrations]

    Browser <-->|Dashboard REST: auth, tasks, reminders, notes, activity| API
    Browser -->|Create and bind voice session| API
    Browser <-->|Audio and text over WebSocket| Runner
    Runner --> STT --> LLM --> TTS --> Runner
    LLM -->|Tool calls| Tools
    Tools -->|Service and voice-session credentials| API
    LLM -.->|Knowledge context| KB
    Tools -.->|Knowledge search| KB
    API -->|Text-chat knowledge context| KB
    API --> ORM --> DB
    Alembic -->|Versioned schema changes| DB
```

FastAPI is the only owner of application database operations. Pipecat handles the live voice pipeline and calls authenticated FastAPI internal APIs for task, reminder, and note tools; it never connects directly to PostgreSQL. SQLAlchemy provides the persistence layer, and Alembic manages PostgreSQL schema changes.
