# HelpMate AI - Your Everyday Voice Assistant

HelpMate AI is a friendly personal assistant for everyday questions, task planning,
reminders, notes, and local knowledge. It preserves the existing Pipecat STT/LLM/TTS
voice pipeline with a modern HelpMate AI personal-assistant experience.

## Features

- Voice conversation through the Pipecat WebSocket runner, including the registered assistant tools
- Dashboard voice conversations stay connected until the user ends the call
- Text messages sent through the same Pipecat pipeline and tool context
- Create, edit, complete, and delete tasks
- Interpret relative task due dates such as "tomorrow"
- Create, list, and delete reminders
- Save, search, edit, and delete notes
- Local Markdown knowledge search
- Optional MOSS semantic retrieval
- Persistent task, reminder, and note data with activity history; assistant chat resets on refresh

## Architecture

- `main.py`: Pipecat runner entry point and dashboard API command
- `src/voice_agent/agent.py`: voice pipeline and LLM context
- `src/voice_agent/tools.py`: SQLite personal-data tools and system prompt
- `src/voice_agent/history.py`: activity history
- `src/voice_agent/knowledge_base.py`: local Markdown search
- `src/voice_agent/moss_index.py`: MOSS index creation and refresh
- `api.py`: FastAPI endpoints for dashboard data and persisted conversation history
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
MOSS_PROJECT_ID=
MOSS_PROJECT_KEY=
MOSS_INDEX_NAME=helpmate-ai-knowledge
MOSS_MODEL_ID=moss-minilm
MOSS_TOP_K=5
MOSS_ALPHA=0.8
```

Do not commit `.env` or `.env.local`.
Relative `HELPMATE_DB_PATH` values are resolved from the project directory, so
starting the backend from a different terminal location still uses the same database.

## Run

Voice agent:

```powershell
python main.py
```

Dashboard API:

```powershell
python main.py api
```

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
