from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from fastapi import WebSocket

from ..config import (
    AUDIO_BURST_BYTES,
    AUDIO_BYTES_PER_SEC,
    AUDIO_CHUNK_SIZE,
    AUDIO_PACING_FACTOR,
)
from ..logging_cfg import get_logger

logger = get_logger(__name__)


class ConnectionManager:
    """Manages the active ESP32 WebSocket connection and paced audio streaming."""

    def __init__(self) -> None:
        self._active: Optional[WebSocket] = None

    @property
    def active_ws(self) -> Optional[WebSocket]:
        return self._active

    @property
    def is_connected(self) -> bool:
        return self._active is not None

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        old = self._active
        self._active = ws
        if old is not None and old is not ws:
            logger.info("Closing stale previous ESP32 WebSocket connection.")
            try:
                await old.close(code=1000)
            except Exception:
                pass
        logger.info("ESP32 connected.")

    def disconnect(self, ws: WebSocket) -> None:
        if self._active is ws:
            self._active = None
            logger.info("ESP32 disconnected.")

    async def send_json_to(self, ws: Optional[WebSocket], payload: dict) -> bool:
        if ws is None:
            return False
        try:
            await ws.send_text(json.dumps(payload))
            return True
        except Exception as e:
            logger.warning("WebSocket send error: %s", e)
            if ws is self._active:
                self._active = None
            return False

    async def send_json_active(self, payload: dict) -> bool:
        return await self.send_json_to(self._active, payload)

    async def send_pcm_stream(self, ws: WebSocket, pcm_audio: bytes, text_snippet: str) -> bool:
        """Stream 16kHz 16-bit mono PCM with an initial prebuffer burst, then real-time pacing."""
        if not await self.send_json_to(ws, {"type": "audio_start", "text": text_snippet[:40]}):
            return False

        # Ensure even byte count for strict 16-bit PCM alignment
        total_len = len(pcm_audio) & ~1
        if total_len == 0:
            return await self.send_json_to(ws, {"type": "audio_end"})

        target_rate = AUDIO_BYTES_PER_SEC * AUDIO_PACING_FACTOR
        burst_end = min(total_len, AUDIO_BURST_BYTES)
        sent_after_burst = 0
        pace_start = 0.0

        for offset in range(0, total_len, AUDIO_CHUNK_SIZE):
            chunk = pcm_audio[offset : min(offset + AUDIO_CHUNK_SIZE, total_len)]
            try:
                await ws.send_bytes(chunk)
            except Exception as e:
                logger.warning("WebSocket binary audio send error: %s", e)
                if ws is self._active:
                    self._active = None
                return False

            end_pos = offset + len(chunk)
            if end_pos <= burst_end:
                # Yield briefly during initial burst so event loop stays responsive
                await asyncio.sleep(0.005)
                if end_pos == burst_end:
                    pace_start = time.monotonic()
            else:
                sent_after_burst += len(chunk)
                expected_elapsed = sent_after_burst / target_rate
                actual_elapsed = time.monotonic() - pace_start
                wait_sec = expected_elapsed - actual_elapsed
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)

        return await self.send_json_to(ws, {"type": "audio_end"})


ws_manager = ConnectionManager()
