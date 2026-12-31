"""HelpMate AI entry point."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
SRC_DIR = PROJECT_DIR / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from voice_agent.moss_index import main as create_moss_index  # noqa: E402
from voice_agent.history import list_history  # noqa: E402


async def bot(runner_args: Any):
    from voice_agent.agent import bot as voice_agent_bot

    await voice_agent_bot(runner_args)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in {"history", "activity"}:
        rows = list_history()
        if not rows:
            print("No HelpMate activity yet.")
            return
        for row in rows:
            print(f"{row['created_at']}  [{row['kind']}]  {row['title']}")
        return

    if len(sys.argv) > 1 and sys.argv[1] in {"api", "dashboard-api"}:
        import uvicorn
        uvicorn.run("api:app", host="127.0.0.1", port=8000, reload=False)
        return

    if len(sys.argv) > 1 and sys.argv[1] in {"moss-index", "create-moss-index"}:
        create_moss_index()
        return

    from pipecat.runner.run import main as pipecat_main

    pipecat_main()


if __name__ == "__main__":
    main()