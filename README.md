# HelpMate AI

### Your everyday voice assistant

## Project overview

HelpMate AI is a voice-first personal assistant with a React dashboard and a real-time Pipecat voice pipeline. Users can speak or send text, ask questions grounded in local knowledge, and manage tasks, reminders, and personal notes. The authenticated FastAPI backend provides user-scoped APIs and stores application data in PostgreSQL. The dashboard displays an in-session assistant transcript and a persistent activity history for task, reminder, and note changes.

## Architecture

```mermaid
flowchart LR
    subgraph Client[React client]
        UI[React dashboard<br/>Vite and TypeScript]
    end

    subgraph Backend[FastAPI backend]
        PublicAPI[REST API<br/>Authentication and dashboard data]
        InternalAPI[Protected internal API<br/>Service and voice-session validation]
        ORM[SQLAlchemy sessions and ORM]
    end

    subgraph Pipecat[Pipecat runner and voice pipeline]
        Runner[Runner start endpoint]
        Transport[WebSocket transport]
        Turn[Input and user-turn aggregation]
        STT[Groq Whisper<br/>Speech to Text]
        Retrieval[Optional MOSS retrieval]
        LLM[OpenRouter LLM<br/>Response and tool calls]
        ToolRouter[Pipecat tool handlers<br/>One HTTP client per session]
        TTS[Groq Orpheus<br/>Text to Speech]
    end

    Knowledge[Local Markdown knowledge base]
    PostgreSQL[(PostgreSQL)]
    Alembic[Alembic migrations]

    UI <-->|1. Login, dashboard REST, create voice session| PublicAPI
    UI -->|2. Start bot over HTTP| Runner
    Runner -->|3. WebSocket details and runner token| UI
    UI -->|4. Bind runner token to voice session| PublicAPI
    UI <-->|5. WebSocket: user audio/text and assistant output| Transport

    Transport -->|Audio frames| STT
    STT -->|Transcription| Turn
    Transport -->|Typed text| Turn
    Turn -->|MOSS enabled| Retrieval
    Retrieval --> LLM
    Turn -.->|MOSS disabled| LLM

    LLM -->|Function call| ToolRouter
    ToolRouter -->|Authenticated HTTP request| InternalAPI
    InternalAPI -->|User-scoped database operation| ORM
    ORM --> PostgreSQL
    InternalAPI -->|JSON tool result| ToolRouter
    ToolRouter -->|Tool result added to LLM context| LLM
    ToolRouter -->|Knowledge-search tool| Knowledge
    Knowledge -->|Relevant snippets| ToolRouter

    LLM -->|Assistant response text| TTS
    TTS -->|Audio frames| Transport
    Alembic -->|Versioned schema changes| PostgreSQL
```

### Voice-session flow

1. The React client authenticates and asks FastAPI to create a scoped voice session.
2. The client starts the Pipecat runner and receives WebSocket connection details and a runner token.
3. The client binds that runner token to the voice session through FastAPI, then opens the WebSocket.
4. Pipecat routes spoken audio through Whisper and typed text directly into its user-turn context. Optional MOSS retrieval can add context before the OpenRouter LLM responds.
5. When the LLM requests a task, reminder, note, or knowledge tool, Pipecat runs the tool in its per-session context. Data tools call FastAPI's protected internal API and return the JSON result to the LLM context.
6. The LLM response goes through Orpheus TTS and back to the React client over the WebSocket.

FastAPI remains the only owner of application database operations. Pipecat does not connect to PostgreSQL; SQLAlchemy provides persistence, and Alembic manages schema changes.

## Tech stack

| Area | Technologies |
|---|---|
| Frontend | React, TypeScript, Vite |
| Backend | Python, FastAPI, Pydantic |
| AI and LLM | OpenRouter, MOSS semantic retrieval |
| Voice processing | Pipecat, Groq Whisper STT, Groq Orpheus TTS, Silero VAD |
| Database | PostgreSQL, SQLAlchemy 2.x, psycopg 3, Alembic |
| Authentication and security | PyJWT, Argon2, CSRF tokens, secure cookie controls, user-scoped authorization |
| Supporting libraries | HTTPX, python-dotenv, email-validator |
