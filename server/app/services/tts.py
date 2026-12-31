from __future__ import annotations

import asyncio
from typing import AsyncIterator

import edge_tts

from ..config import FFMPEG_PATH, TTS_TIMEOUT_SEC
from ..logging_cfg import get_logger
from ..utils.text import clean_for_tts

logger = get_logger(__name__)


async def _kill_and_wait(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        except Exception:
            pass
    try:
        await proc.wait()
    except Exception:
        pass


async def _drain_stderr(stream: asyncio.StreamReader | None, label: str = "TTS") -> None:
    if stream is None:
        return
    chunks = []
    try:
        while True:
            data = await stream.read(4096)
            if not data:
                break
            if len(chunks) < 4:
                chunks.append(data)
    except Exception:
        return
    if chunks:
        msg = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if msg:
            logger.warning("[%s ffmpeg stderr] %s", label, msg[:400])


async def stream_tts_mp3(text: str, voice: str) -> AsyncIterator[bytes]:
    """Stream MP3 audio chunks directly from Edge-TTS with low memory usage."""
    cleaned = clean_for_tts(text) or "Theek hai."
    communicate = edge_tts.Communicate(cleaned, voice)
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            yield chunk["data"]


async def _tts_pcm_once(cleaned: str, voice: str) -> bytes:
    """Convert cleaned text to 16kHz 16-bit mono PCM via Edge-TTS piped into ffmpeg."""
    proc = await asyncio.create_subprocess_exec(
        FFMPEG_PATH,
        "-loglevel", "error",
        "-i", "pipe:0",
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "-ar", "16000",
        "-ac", "1",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(_drain_stderr(proc.stderr, "TTS"))
    pcm_out = bytearray()
    got_mp3 = False

    async def feed_stdin() -> None:
        nonlocal got_mp3
        communicate = edge_tts.Communicate(cleaned, voice)
        try:
            async for chunk in communicate.stream():
                if chunk.get("type") == "audio" and chunk.get("data"):
                    got_mp3 = True
                    if proc.stdin is not None:
                        proc.stdin.write(chunk["data"])
                        await proc.stdin.drain()
        finally:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                    await proc.stdin.wait_closed()
                except Exception:
                    pass

    async def read_stdout() -> None:
        if proc.stdout is None:
            return
        while True:
            data = await proc.stdout.read(4096)
            if not data:
                break
            pcm_out.extend(data)

    try:
        await asyncio.gather(feed_stdin(), read_stdout())
        rc = await proc.wait()
        await stderr_task
        if not got_mp3:
            return b""
        if rc != 0:
            raise RuntimeError(f"ffmpeg TTS decode failed with exit code {rc}")
        # Strictly preserve 16-bit sample (even byte) alignment
        if len(pcm_out) & 1:
            pcm_out.pop()
        return bytes(pcm_out)
    except BaseException:
        await _kill_and_wait(proc)
        stderr_task.cancel()
        raise


async def text_to_pcm(text: str, voice: str) -> bytes:
    """Convert text to 16kHz 16-bit mono PCM with timeout and 1 retry for Edge-TTS flakiness."""
    cleaned = clean_for_tts(text) or "Theek hai."
    last_err: Exception | None = None
    for attempt in (1, 2):
        try:
            return await asyncio.wait_for(
                _tts_pcm_once(cleaned, voice),
                timeout=TTS_TIMEOUT_SEC,
            )
        except Exception as e:
            last_err = e
            logger.warning("TTS attempt %d failed (%s): %s", attempt, voice, e)
            if attempt == 1:
                await asyncio.sleep(0.3)
    if last_err is not None:
        raise last_err
    return b""
