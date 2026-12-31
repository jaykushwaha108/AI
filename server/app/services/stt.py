from __future__ import annotations

import array
import io
import math
import wave

from groq import Groq

from ..config import GROQ_API_KEY, LLM_TIMEOUT_SEC, STT_MODEL, WHISPER_PROMPT
from ..logging_cfg import get_logger

logger = get_logger(__name__)

_sync_client: Groq | None = None

SILENCE_HALLUCINATIONS = {
    "thank you.",
    "thank you",
    "thanks for watching.",
    "thanks for watching",
    "you",
    "you.",
    "bye.",
    "bye",
    "subtitles by",
    "amara.org",
    "please subscribe",
    "subscribe",
    "धन्यवाद",
    "धन्यवाद।",
    "शुक्रिया",
    "शुक्रिया।",
}


def get_sync_groq_client() -> Groq:
    global _sync_client
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not configured.")
    if _sync_client is None:
        _sync_client = Groq(api_key=GROQ_API_KEY, timeout=LLM_TIMEOUT_SEC, max_retries=2)
    return _sync_client


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def transcribe_audio(pcm_bytes: bytes) -> str:
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 3200:
        return ""

    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable_len])
    peak = max((abs(s) for s in samples), default=0)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0
    logger.info("Audio stats: bytes=%d peak=%d rms=%.1f", usable_len, peak, rms)
    if peak < 150 or rms < 30:
        return ""

    wav_bytes = pcm_to_wav(pcm_bytes[:usable_len])
    client = get_sync_groq_client()
    kwargs = {
        "file": ("audio.wav", wav_bytes),
        "model": STT_MODEL,
        "response_format": "text",
        "temperature": 0.0,
    }
    if WHISPER_PROMPT:
        kwargs["prompt"] = WHISPER_PROMPT

    resp = client.audio.transcriptions.create(**kwargs)
    text = (resp or "").strip()
    if rms < 150 and text.lower() in SILENCE_HALLUCINATIONS:
        logger.info("Filtered Whisper hallucination on low RMS (%.1f): %r", rms, text)
        return ""
    return text
