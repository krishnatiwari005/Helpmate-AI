"""HelpMate AI voice and text pipeline."""

from __future__ import annotations

from datetime import datetime

from pipecat.frames.frames import TTSSpeakFrame
from pipecat.processors.aggregators.llm_context import LLMContext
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
    acquire_api_client,
    release_api_client,
)


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    require_env("GROQ_API_KEY", "OPENROUTER_API_KEY", "HELPMATE_SERVICE_TOKEN")
    stt = create_groq_stt()
    current_date = datetime.now().astimezone().date().isoformat()
    llm = create_openrouter_llm(
        HELPMATE_SYSTEM_PROMPT.replace("{current_date}", current_date)
    )
    tts = create_groq_tts()

    @llm.event_handler("on_function_calls_started")
    async def on_function_calls_started(service, function_calls):
        await tts.queue_frame(
            TTSSpeakFrame("One moment while I check that.", append_to_context=False)
        )

    context = LLMContext(tools=HELPMATE_TOOLS)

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

    await acquire_api_client()
    try:
        await run_pipeline(
            transport,
            runner_args,
            processors,
            context=context,
            metrics=True,
        )
    finally:
        await release_api_client()


async def bot(runner_args: RunnerArguments):
    """WebRTC bot entry point used by Pipecat's development runner."""
    transport = await make_transport(runner_args)
    await run_bot(transport, runner_args)

