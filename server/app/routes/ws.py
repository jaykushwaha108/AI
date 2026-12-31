from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..auth import extract_token, is_token_valid
from ..config import MAX_AUDIO_BUFFER_BYTES, MIN_AUDIO_BUFFER_BYTES
from ..db import add_message, get_settings, get_volume_int
from ..logging_cfg import get_logger
from ..services.llm import ask_llm
from ..services.stt import transcribe_audio
from ..services.tts import text_to_pcm
from ..utils.async_compat import run_in_thread
from ..ws.manager import ws_manager

logger = get_logger(__name__)
router = APIRouter()


@router.websocket("/ws")
async def esp32_ws(ws: WebSocket):
    tok = extract_token(ws.headers, ws.query_params)
    if not is_token_valid(tok):
        await ws.close(code=1008)
        return

    await ws_manager.connect(ws)
    saved_settings = await run_in_thread(get_settings)
    saved_vol = get_volume_int(saved_settings)
    await ws_manager.send_json_to(ws, {"type": "iot", "action": "volume", "level": saved_vol})

    audio_buffer = bytearray()
    processing = False

    async def send_to_this_ws(payload: dict) -> bool:
        return await ws_manager.send_json_to(ws, payload)

    try:
        while True:
            data = await ws.receive()
            if data.get("type") == "websocket.disconnect":
                break

            if "bytes" in data and data["bytes"] is not None:
                if processing:
                    continue
                remaining = MAX_AUDIO_BUFFER_BYTES - len(audio_buffer)
                if remaining > 0:
                    audio_buffer.extend(data["bytes"][:remaining])
                continue

            if "text" in data and data["text"] is not None:
                try:
                    msg = json.loads(data["text"])
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue

                mtype = msg.get("type")
                if mtype == "start_audio":
                    audio_buffer.clear()
                    logger.info("[ESP32] Listening...")
                elif mtype == "end_audio":
                    if processing:
                        logger.warning("Ignoring duplicate end_audio while processing.")
                        continue

                    raw_pcm = bytes(audio_buffer)
                    # Clear immediately so a stray end_audio can never re-process stale speech
                    audio_buffer.clear()

                    if len(raw_pcm) < MIN_AUDIO_BUFFER_BYTES:
                        await send_to_this_ws({"type": "status", "text": "Ready"})
                        continue

                    processing = True
                    await send_to_this_ws({"type": "status", "text": "Thinking..."})
                    try:
                        user_text = await run_in_thread(transcribe_audio, raw_pcm)
                        if not user_text:
                            await send_to_this_ws({"type": "status", "text": "Ready"})
                            continue

                        reply = await ask_llm(user_text, send_to_this_ws)
                        await run_in_thread(add_message, "user", user_text)

                        if reply.startswith("__MUSIC_STARTED__:"):
                            music_title = reply.split(":", 1)[1]
                            await run_in_thread(add_message, "assistant", f"Playing: {music_title}")
                            continue

                        await run_in_thread(add_message, "assistant", reply)
                        settings = await run_in_thread(get_settings)
                        pcm_audio = await text_to_pcm(reply, settings.get("voice", "hi-IN-SwaraNeural"))
                        if not pcm_audio:
                            await send_to_this_ws({"type": "status", "text": "Ready"})
                            continue

                        if not await ws_manager.send_pcm_stream(ws, pcm_audio, reply):
                            break
                    except Exception as e:
                        logger.exception("Voice pipeline error: %s", e)
                        await send_to_this_ws({"type": "status", "text": "Error!"})
                    finally:
                        processing = False
    except (WebSocketDisconnect, RuntimeError, Exception) as e:
        logger.info("ESP32 WebSocket ended (%s)", type(e).__name__)
    finally:
        ws_manager.disconnect(ws)
