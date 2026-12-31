from __future__ import annotations

import asyncio
import json
from typing import List

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

from ..config import STATIC_DIR
from ..db import (
    add_memory,
    add_message,
    clear_history,
    delete_memory,
    get_backend,
    get_history,
    get_memories,
    get_settings,
    save_settings,
)
from ..logging_cfg import get_logger
from ..schemas import ChatRequest, MemoryCreate, MusicPlayRequest, SettingsUpdate
from ..services.llm import ask_llm, get_rate_limit_info
from ..services.music import music_manager
from ..services.tts import stream_tts_mp3
from ..utils.async_compat import run_in_thread
from ..utils.security import is_safe_public_url
from ..ws.manager import ws_manager

logger = get_logger(__name__)
router = APIRouter()

_DASHBOARD_PATH = STATIC_DIR / "index.html"


@router.get("/health")
async def health_check():
    return {"ok": True, "db": get_backend()}


@router.get("/api/state")
async def api_state():
    settings, history, memories = await asyncio.gather(
        run_in_thread(get_settings),
        run_in_thread(get_history, 50),
        run_in_thread(get_memories, 30),
    )
    return {
        "connected": ws_manager.is_connected,
        "db_backend": get_backend(),
        "settings": settings,
        "history": history,
        "memories": memories,
        "rate_limit": get_rate_limit_info(),
        "music": music_manager.public_state(),
    }


@router.get("/api/limits")
async def api_limits():
    """Return latest Groq rate limit info captured from last API call."""
    return get_rate_limit_info() or {"note": "Send a message first to see rate limit info."}


@router.post("/api/test-chat")
async def api_test_chat(body: ChatRequest):
    user_text = body.text
    if not user_text:
        return {"error": "Please enter a message first!"}

    iot_log: List[str] = []

    async def tee_send(payload: dict) -> bool:
        raw = json.dumps(payload)
        iot_log.append(raw)
        if ws_manager.is_connected:
            return await ws_manager.send_json_active(payload)
        logger.info("[SIMULATED ESP32] %s", raw)
        return True

    async def music_send(payload: dict) -> bool:
        raw = json.dumps(payload)
        iot_log.append(raw)
        if ws_manager.is_connected:
            return await ws_manager.send_json_active(payload)
        return False

    try:
        reply = await ask_llm(user_text, tee_send, music_sender=music_send if ws_manager.is_connected else None)
        await run_in_thread(add_message, "user", user_text)
        if reply.startswith("__MUSIC_STARTED__:"):
            reply = "Playing: " + reply.split(":", 1)[1]
        await run_in_thread(add_message, "assistant", reply)
        return {"reply": reply, "iot": iot_log}
    except Exception as e:
        logger.exception("Test chat error: %s", e)
        return {"error": str(e)}


@router.post("/api/settings")
async def api_save_settings(body: SettingsUpdate):
    payload = body.model_dump(exclude_none=True)
    await run_in_thread(save_settings, payload)
    return {"ok": True}


@router.post("/api/clear")
async def api_clear():
    await run_in_thread(clear_history)
    return {"ok": True}


@router.post("/api/memory")
async def api_add_memory(body: MemoryCreate):
    if body.fact:
        await run_in_thread(add_memory, body.fact)
    mems = await run_in_thread(get_memories, 30)
    return {"ok": True, "memories": mems}


@router.delete("/api/memory/{mem_id}")
async def api_del_memory(mem_id: int):
    await run_in_thread(delete_memory, mem_id)
    mems = await run_in_thread(get_memories, 30)
    return {"ok": True, "memories": mems}


@router.post("/api/led/{state}")
async def api_led(state: str):
    if state not in ("on", "off"):
        raise HTTPException(status_code=400, detail="State must be 'on' or 'off'")
    if ws_manager.is_connected and await ws_manager.send_json_active(
        {"type": "iot", "action": "led", "state": state}
    ):
        return {"ok": True}
    return {"ok": False, "error": "ESP32 not connected"}


@router.post("/api/volume/{level}")
async def api_volume(level: int):
    level = max(0, min(100, level))
    await run_in_thread(save_settings, {"volume": str(level)})
    if ws_manager.is_connected and await ws_manager.send_json_active(
        {"type": "iot", "action": "volume", "level": level}
    ):
        return {"ok": True, "level": level}
    return {"ok": True, "level": level, "note": "Saved (ESP32 offline, will sync on connect)"}


@router.post("/api/music/play")
async def api_music_play(body: MusicPlayRequest):
    sender = ws_manager.send_json_active if ws_manager.is_connected else None
    ok, info = await music_manager.trigger_http_music(sender, body.query, body.kind)
    return {"ok": ok, "info": info, "music": music_manager.public_state()}


@router.post("/api/music/stop")
async def api_music_stop():
    music_manager.stop()
    return {"ok": True}


@router.get("/api/music/stream")
async def api_music_stream(sid: int = 0):
    """Dedicated HTTP raw 16kHz 16-bit mono PCM stream for ESP32."""
    info = music_manager.get_stream_info(sid)
    if info is None:
        return StreamingResponse(iter([b""]), media_type="application/octet-stream", status_code=404)

    active_sid, stream_url = info
    if not await run_in_thread(is_safe_public_url, stream_url):
        return StreamingResponse(iter([b""]), media_type="application/octet-stream", status_code=403)

    return StreamingResponse(
        music_manager.stream_pcm(active_sid, stream_url),
        media_type="application/octet-stream",
    )


@router.get("/api/speak")
async def api_speak(text: str):
    """Stream MP3 audio directly to browser with low RAM usage."""
    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="Text must not be empty.")
    settings = await run_in_thread(get_settings)
    voice = settings.get("voice", "hi-IN-SwaraNeural")

    async def safe_stream():
        try:
            async for chunk in stream_tts_mp3(text, voice):
                yield chunk
        except Exception as e:
            logger.warning("Browser TTS stream failed (%s): %s", voice, e)

    return StreamingResponse(
        safe_stream(),
        media_type="audio/mpeg",
        headers={"Content-Disposition": "inline"},
    )


@router.head("/")
async def dashboard_head():
    return HTMLResponse("", status_code=200)


@router.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(_DASHBOARD_PATH.read_text(encoding="utf-8"))
