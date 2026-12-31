"""Shared Groq speech services for the staged and production voice agents."""

from __future__ import annotations

import io
import os
import re
import textwrap
import wave
from collections.abc import AsyncGenerator
from datetime import date

from loguru import logger
from openai import APIError, AsyncOpenAI
from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.openai.stt import OpenAISTTService
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language

from .config import load_local_environment

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_STT_MODEL = "whisper-large-v3-turbo"
GROQ_TTS_MODEL = "canopylabs/orpheus-v1-english"
GROQ_TTS_VOICE = "austin"
ORPHEUS_SAMPLE_RATE = 24_000
ORPHEUS_MAX_INPUT_CHARS = 200
ORPHEUS_AUDIO_CHUNK_SIZE = 8_192

_ISO_DATE = re.compile(
    r"(?<![\w/.-])(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"(?![\w/-]|[ T]\d)"
)
_YEAR_FIRST_SLASH_DATE = re.compile(
    r"(?<![\w/.-])(?P<year>\d{4})/(?P<month>\d{1,2})/(?P<day>\d{1,2})"
    r"(?![\w/-]|[ T]\d)"
)
_SLASH_DATE = re.compile(
    r"(?<![\w/.-])(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{4})"
    r"(?![\w/-]|[ T]\d)"
)
_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_ORDINALS = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh",
    "eighth", "ninth", "tenth", "eleventh", "twelfth", "thirteenth",
    "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth",
    "nineteenth", "twentieth", "twenty-first", "twenty-second", "twenty-third",
    "twenty-fourth", "twenty-fifth", "twenty-sixth", "twenty-seventh",
    "twenty-eighth", "twenty-ninth", "thirtieth", "thirty-first",
)


def _spoken_year(year: int) -> str:
    """Speak common calendar years naturally without a number-word dependency."""
    if 2000 <= year <= 2009:
        remainder = year % 100
        if remainder == 0:
            return "two thousand"
        return f"two thousand {_spoken_two_digit(remainder)}"
    if 1000 <= year <= 2999:
        century, remainder = divmod(year, 100)
        if remainder:
            return f"{_spoken_two_digit(century)} {_spoken_two_digit(remainder)}"
        return f"{_spoken_two_digit(century)} hundred"
    return str(year)


def _spoken_two_digit(number: int) -> str:
    ones = (
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    )
    teens = (
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen",
    )
    tens = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
    if number < 10:
        return ones[number]
    if number < 20:
        return teens[number - 10]
    decade, remainder = divmod(number, 10)
    return tens[decade] if remainder == 0 else f"{tens[decade]}-{ones[remainder]}"


def format_dates_for_speech(text: str) -> str:
    """Expand standalone calendar dates for TTS while leaving display text intact."""

    def replace(match: re.Match[str]) -> str:
        year = int(match.group("year"))
        month = int(match.group("month"))
        day = int(match.group("day"))
        try:
            date(year, month, day)
        except ValueError:
            return match.group(0)
        return f"{_MONTH_NAMES[month - 1]} {_ORDINALS[day - 1]}, {_spoken_year(year)}"

    text = _ISO_DATE.sub(replace, text)
    text = _YEAR_FIRST_SLASH_DATE.sub(replace, text)
    return _SLASH_DATE.sub(replace, text)

load_local_environment()


def _configured_model(env_name: str, default: str) -> str:
    model = os.getenv(env_name, default).strip()
    if not model:
        raise RuntimeError(f"{env_name} must not be empty.")
    return model


def require_groq_api_key() -> str:
    """Return the configured Groq key or explain how to configure it."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Set GROQ_API_KEY in .env or .env.local.")
    return api_key


def create_groq_stt() -> OpenAISTTService:
    """Create utterance-based Whisper transcription through Groq."""
    return OpenAISTTService(
        api_key=require_groq_api_key(),
        base_url=GROQ_BASE_URL,
        settings=OpenAISTTService.Settings(
            model=_configured_model("GROQ_STT_MODEL", GROQ_STT_MODEL),
            language=Language.EN,
        ),
    )


def _split_orpheus_text(text: str) -> list[str]:
    return textwrap.wrap(
        text.strip(),
        width=ORPHEUS_MAX_INPUT_CHARS,
        break_long_words=True,
        break_on_hyphens=False,
    )


def _decode_wav(audio_data: bytes) -> tuple[bytes, int, int]:
    with wave.open(io.BytesIO(audio_data), "rb") as audio_file:
        if audio_file.getsampwidth() != 2:
            raise ValueError("Groq Orpheus returned audio that is not 16-bit PCM.")
        pcm_audio = audio_file.readframes(audio_file.getnframes())
        if not pcm_audio:
            raise ValueError("Groq Orpheus returned an empty WAV audio stream.")
        return pcm_audio, audio_file.getframerate(), audio_file.getnchannels()


class GroqOrpheusTTSService(TTSService):
    """Convert Groq Orpheus WAV responses into Pipecat PCM audio frames."""

    def __init__(self) -> None:
        self._model = _configured_model("GROQ_TTS_MODEL", GROQ_TTS_MODEL)
        self._voice = os.getenv("GROQ_TTS_VOICE", GROQ_TTS_VOICE).strip()
        if not self._voice:
            raise RuntimeError("GROQ_TTS_VOICE must not be empty.")
        super().__init__(
            sample_rate=ORPHEUS_SAMPLE_RATE,
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(
                model=self._model,
                voice=self._voice,
                language=None,
            ),
        )
        self._client = AsyncOpenAI(
            api_key=require_groq_api_key(),
            base_url=GROQ_BASE_URL,
        )

    async def run_tts(
        self, text: str, context_id: str
    ) -> AsyncGenerator[Frame | None]:
        if not text.strip():
            return

        await self.start_tts_usage_metrics(text)
        speech_text = format_dates_for_speech(text)
        first_audio_chunk = True
        try:
            for request_text in _split_orpheus_text(speech_text):
                wav_data = bytearray()
                async with self._client.audio.speech.with_streaming_response.create(
                    model=self._model,
                    input=request_text,
                    voice=self._voice,
                    response_format="wav",
                ) as response:
                    async for chunk in response.iter_bytes(ORPHEUS_AUDIO_CHUNK_SIZE):
                        if chunk:
                            if first_audio_chunk:
                                await self.stop_ttfb_metrics()
                                first_audio_chunk = False
                            wav_data.extend(chunk)

                pcm_audio, sample_rate, num_channels = _decode_wav(bytes(wav_data))
                frame_size = 2 * num_channels
                chunk_size = max(
                    frame_size,
                    ORPHEUS_AUDIO_CHUNK_SIZE
                    - ORPHEUS_AUDIO_CHUNK_SIZE % frame_size,
                )
                for offset in range(0, len(pcm_audio), chunk_size):
                    yield TTSAudioRawFrame(
                        pcm_audio[offset : offset + chunk_size],
                        sample_rate,
                        num_channels,
                        context_id=context_id,
                    )
        except (APIError, wave.Error, EOFError, ValueError) as exc:
            error = f"Groq Orpheus TTS request failed: {exc}"
            logger.error(error)
            yield ErrorFrame(error=error)


def create_groq_tts() -> GroqOrpheusTTSService:
    """Create the configured Groq Orpheus English speech service."""
    return GroqOrpheusTTSService()
