"""HelpMate AI voice and text pipeline."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from pipecat.frames.frames import TTSSpeakFrame
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.runner.types import RunnerArguments
from pipecat.transports.base_transport import BaseTransport

from .groq import create_groq_stt, create_groq_tts
from .moss import make_moss_retrieval_processor
from .openrouter import create_openrouter_llm
from .pipeline import (
    MetricsPrinter,
    make_transport,
    make_user_turn_params,
    require_env,
    run_pipeline,
)
from .tools import (
    HELPMATE_SYSTEM_PROMPT,
    HELPMATE_TOOLS,
    HelpMateApiSession,
    HelpMateSessionContext,
    verify_voice_session,
    HelpMateApiError,
)


def extract_voice_session_token(runner_args: RunnerArguments) -> str | None:
    body = getattr(runner_args, "body", None)
    if isinstance(body, dict):
        session_token = body.get("helpmate_runner_token")
        if not isinstance(session_token, str):
            session_token = body.get("helpmate_session_token")
        if isinstance(session_token, str) and session_token.strip():
            return session_token.strip()

    websocket = getattr(runner_args, "websocket", None)
    websocket_url = getattr(websocket, "url", None)
    query = getattr(websocket_url, "query", "")
    if isinstance(query, str):
        runner_values = parse_qs(query).get("token", [])
        if runner_values:
            return runner_values[0].strip() or None
        values = parse_qs(query).get("helpmate_session_token", [])
        if values:
            return values[0].strip() or None
    return None


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    require_env("GROQ_API_KEY", "OPENROUTER_API_KEY", "HELPMATE_SERVICE_TOKEN")
    session_token = extract_voice_session_token(runner_args)
    if not isinstance(session_token, str) or not session_token.strip():
        raise RuntimeError(
            "Missing authenticated HelpMate voice-session credential. "
            "Start the voice session through FastAPI."
        )
    session_token = session_token.strip()

    try:
        async with HelpMateApiSession(session_token) as api_session:
            session_info = await verify_voice_session(api_session)
            stt = create_groq_stt()
            timezone_name = session_info.get("timezone_name")
            if isinstance(timezone_name, str) and timezone_name:
                current_date = datetime.now(ZoneInfo(timezone_name)).date().isoformat()
            else:
                current_date = datetime.now(UTC).date().isoformat()
            llm = create_openrouter_llm(
                HELPMATE_SYSTEM_PROMPT.replace("{current_date}", current_date).replace(
                    "{current_timezone}", timezone_name or "unknown"
                )
            )
            tts = create_groq_tts()

            @llm.event_handler("on_function_calls_started")
            async def on_function_calls_started(service, function_calls):
                await tts.queue_frame(
                    TTSSpeakFrame("One moment while I check that.", append_to_context=False)
                )

            context = HelpMateSessionContext(api_session, HELPMATE_TOOLS)

            user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
                context,
                user_params=make_user_turn_params(interruptions=True),
            )
            moss_retrieval = await make_moss_retrieval_processor()

            processors = [
                transport.input(),
                stt,
                user_aggregator,
            ]

            if moss_retrieval is not None:
                processors.append(moss_retrieval)

            processors.extend(
                [
                    llm,
                    tts,
                    transport.output(),
                    assistant_aggregator,
                    MetricsPrinter(),
                ]
            )

            await run_pipeline(
                transport,
                runner_args,
                processors,
                context=context,
                metrics=True,
            )
    except HelpMateApiError as exc:
        raise RuntimeError(str(exc)) from exc


async def bot(runner_args: RunnerArguments):
    """WebRTC bot entry point used by Pipecat's development runner."""
    transport = await make_transport(runner_args)
    await run_bot(transport, runner_args)

