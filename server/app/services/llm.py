from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable, Optional

from groq import AsyncGroq

from ..config import FEMALE_VOICES, GROQ_API_KEY, LLM_MAX_RETRIES, LLM_TIMEOUT_SEC
from ..db import add_memory, forget_memory_matching, get_history, get_memories, get_settings, get_volume_int, save_settings
from ..logging_cfg import get_logger
from ..utils.async_compat import run_in_thread
from .music import music_manager
from .weather import fetch_weather

logger = get_logger(__name__)

WsSender = Callable[[dict], Awaitable[bool]]

_async_client: AsyncGroq | None = None
rate_limit_info: dict = {}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "control_led",
            "description": (
                "Call this ONLY when the user explicitly requests to turn ON or OFF a physical room light "
                "or LED (e.g. 'light on karo', 'batti bujha do', 'turn off light'). DO NOT call this for general questions."
            ),
            "parameters": {
                "type": "object",
                "properties": {"state": {"type": "string", "enum": ["on", "off"]}},
                "required": ["state"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": (
                "Call this ONLY when the user explicitly asks to change, increase, decrease, mute, or set "
                "the speaker volume (e.g. 'volume high karo', 'volume low karo', 'volume medium karo', "
                "'awaz tez karo', 'awaz kam karo', 'volume 40% karo', 'mute kar do')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": (
                            "Target volume percentage from 0 to 100. Presets: mute=0, low=25, medium=55, "
                            "high=85, full/max=100. If user asks to increase/decrease slightly, adjust relative to current volume."
                        ),
                    }
                },
                "required": ["level"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_music",
            "description": (
                "Call this ONLY when the user asks to play a song, music, bhajan, lo-fi, ambient sound, or radio station "
                "(e.g. 'Kesariya song bajao', 'Tum Hi Ho sunao', 'lofi music play karo', 'Hindi radio chalao', 'rain sound bajao')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Song name, artist + song, or radio/genre keyword (e.g. 'Kesariya', 'lofi', 'hindi radio', 'rain').",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "song", "radio"],
                        "description": "Use 'radio' for live radio/FM/lofi/ambient streams, 'song' for a specific song by name, or 'auto'.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Call this when the user asks about live weather, temperature, rain, or mausam for any city "
                "or their default city (e.g. 'aaj ka mausam kaisa hai', 'Delhi me weather kya hai', 'kya aaj barish hogi')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "City name (e.g. 'Indore', 'Delhi', 'Mumbai'). Leave empty to use user's saved default city.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": (
                "Call this when the user tells you something personal to remember long-term across reboots "
                "(e.g. 'yaad rakhna mera naam Jay hai', 'mera shehar Bhopal hai', 'mujhe chai pasand hai', 'remember my birthday is 5 May')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "Concise third-person or clear statement of the fact to remember (e.g. 'User ka naam Jay hai', 'User ka shehar Bhopal hai').",
                    }
                },
                "required": ["fact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_memory",
            "description": (
                "Call this when the user asks to forget a previously remembered personal fact "
                "(e.g. 'mera naam bhool jao', 'birthday wali memory delete karo')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "Keyword of the memory to delete (e.g. 'naam', 'birthday', 'Bhopal').",
                    }
                },
                "required": ["keyword"],
            },
        },
    },
]


def get_async_groq_client() -> AsyncGroq:
    global _async_client
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not configured.")
    if _async_client is None:
        _async_client = AsyncGroq(
            api_key=GROQ_API_KEY,
            timeout=LLM_TIMEOUT_SEC,
            max_retries=LLM_MAX_RETRIES,
        )
    return _async_client


async def close_llm_client() -> None:
    global _async_client
    if _async_client is not None:
        try:
            await _async_client.close()
        except Exception:
            pass
    _async_client = None


def get_rate_limit_info() -> dict:
    return dict(rate_limit_info)


async def ask_llm(
    user_text: str,
    ws_sender: WsSender,
    music_sender: Optional[WsSender] = None,
) -> str:
    global rate_limit_info
    settings, history, memories = await asyncio.gather(
        run_in_thread(get_settings),
        run_in_thread(get_history, 10),
        run_in_thread(get_memories, 20),
    )

    cur_vol = get_volume_int(settings)
    cur_city = settings.get("city", "Indore")
    cur_voice = settings.get("voice", "hi-IN-SwaraNeural")
    is_female = cur_voice in FEMALE_VOICES
    gender_rule = (
        "GRAMMAR RULE: Your voice is FEMALE. Always speak as a female in Hindi/Hinglish "
        "(use 'main kar dungi', 'bata rahi hoon', 'samajh gayi', 'kar sakti hoon'; NEVER use 'kar dunga' or 'raha hoon')."
        if is_female
        else "GRAMMAR RULE: Your voice is MALE. Always speak as a male in Hindi/Hinglish "
        "(use 'main kar dunga', 'bata raha hoon', 'samajh gaya', 'kar sakta hoon'; NEVER use 'kar dungi' or 'rahi hoon')."
    )
    mem_block = ""
    if memories:
        mem_lines = "\n".join(f"- {m['fact']}" for m in memories)
        mem_block = f"\n\nLong-term user memories (remember these across reboots):\n{mem_lines}"

    sys_prompt = (
        f"Your name is {settings['name']}. {settings['prompt']} {gender_rule} "
        f"Current ESP32 speaker volume is {cur_vol}%. Default weather city is {cur_city}."
        f"{mem_block}"
    )
    messages = [{"role": "system", "content": sys_prompt}]
    for h in history:
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_text})

    client = get_async_groq_client()
    raw = await client.chat.completions.with_raw_response.create(
        model=settings["model"],
        messages=messages,
        tools=TOOLS,
        tool_choice="auto",
        max_tokens=800,
        temperature=0.7,
    )

    raw_headers = getattr(raw, "headers", None)
    if raw_headers:
        rate_limit_info = {
            "req_limit": raw_headers.get("x-ratelimit-limit-requests"),
            "req_remaining": raw_headers.get("x-ratelimit-remaining-requests"),
            "req_reset": raw_headers.get("x-ratelimit-reset-requests"),
            "tok_limit": raw_headers.get("x-ratelimit-limit-tokens"),
            "tok_remaining": raw_headers.get("x-ratelimit-remaining-tokens"),
            "tok_reset": raw_headers.get("x-ratelimit-reset-tokens"),
            "model": settings["model"],
        }

    resp = raw.parse()
    msg = resp.choices[0].message

    if msg.tool_calls:
        tool_replies = []
        music_started_info = None
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception as e:
                logger.warning("Tool args parse error for %s: %s", tc.function.name, e)
                args = {}

            fname = tc.function.name
            if fname == "control_led":
                led_state = "on" if str(args.get("state", "off")).lower() == "on" else "off"
                await ws_sender({"type": "iot", "action": "led", "state": led_state})
                tool_replies.append(f"Light {led_state} kar di hai.")
            elif fname == "set_volume":
                try:
                    level = max(0, min(100, int(args.get("level", 80))))
                except (TypeError, ValueError):
                    level = 80
                await run_in_thread(save_settings, {"volume": str(level)})
                await ws_sender({"type": "iot", "action": "volume", "level": level})
                if level == 0:
                    tool_replies.append("Speaker mute kar diya hai.")
                else:
                    tool_replies.append(f"Volume {level} percent set kar diya hai.")
            elif fname == "play_music":
                query = str(args.get("query") or "").strip()
                kind = str(args.get("kind", "auto"))
                sender = music_sender if music_sender is not None else ws_sender
                ok, info = await music_manager.trigger_http_music(sender, query, kind)
                if ok:
                    music_started_info = info
                else:
                    tool_replies.append(f"Maaf kijiye, {query} ka audio stream nahi mil paya. {info}")
            elif fname == "get_weather":
                city = str(args.get("city") or "").strip() or cur_city
                tool_replies.append(await fetch_weather(city))
            elif fname == "save_memory":
                fact = str(args.get("fact") or "").strip()
                if fact:
                    await run_in_thread(add_memory, fact)
                    tool_replies.append(f"Theek hai, maine yaad rakh liya hai: {fact}")
            elif fname == "forget_memory":
                kw = str(args.get("keyword") or "").strip()
                cnt = await run_in_thread(forget_memory_matching, kw)
                if cnt > 0:
                    tool_replies.append(f"Theek hai, {kw} se judi memory delete kar di hai.")
                else:
                    tool_replies.append(f"{kw} se judi koi memory nahi mili.")

        if music_started_info is not None:
            return f"__MUSIC_STARTED__:{music_started_info}"
        if tool_replies:
            return " ".join(tool_replies)

    # IMPORTANT: Never fall back to msg.reasoning — avoids speaking internal chain-of-thought aloud via TTS.
    content = (msg.content or "").strip()
    if not content:
        logger.warning("LLM returned empty content (model=%s).", settings["model"])
        return "Maaf kijiye, samajh nahi aaya. Kya aap phir se bol sakte hain?"
    return content
