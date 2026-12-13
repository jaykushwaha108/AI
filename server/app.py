from __future__ import annotations

import array
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hmac
import io
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import unicodedata
import urllib.parse
import wave

import aiohttp
from dotenv import load_dotenv
import edge_tts
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from groq import Groq
import imageio_ffmpeg

load_dotenv()

# ---------------- CONFIG ----------------
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assistant.db")
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_DB = os.getenv("MONGODB_DB", "jarvis_db").strip() or "jarvis_db"
API_TOKEN = os.getenv("API_TOKEN", "").strip()
MAX_AUDIO_BUFFER_BYTES = 640 * 1024  # ~20s of 16kHz 16-bit mono PCM
IST_TZ = timezone(timedelta(hours=5, minutes=30))

app = FastAPI(title="Jarvis AI Server")
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

active_esp32: WebSocket | None = None
music_state: dict = {"playing": False, "title": "", "source": "", "url": "", "session_id": 0}
rate_limit_info: dict = {}


# ---------------- AUTH HELPERS ----------------
def _extract_token(headers, query_params) -> str:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x_tok = headers.get("x-api-token", "").strip()
    if x_tok:
        return x_tok
    return (query_params.get("token") or "").strip()


def _token_valid(token: str) -> bool:
    if not API_TOKEN:
        return True
    return bool(token) and hmac.compare_digest(token, API_TOKEN)


@app.middleware("http")
async def api_auth_middleware(request: Request, call_next):
    if API_TOKEN and request.url.path.startswith("/api/"):
        tok = _extract_token(request.headers, request.query_params)
        if not _token_valid(tok):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=401, content={"error": "Unauthorized: invalid or missing API token."})
    return await call_next(request)


# ---------------- TEXT CLEANER FOR TTS ----------------
def clean_for_tts(text: str) -> str:
    """Remove emojis, markdown formatting, smart quotes, and other TTS-unfriendly characters."""
    text = re.sub(r'\*{1,3}(.*?)\*{1,3}', r'\1', text)
    text = re.sub(r'_{1,2}(.*?)_{1,2}', r'\1', text)
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)

    text = text.replace('\u201c', '').replace('\u201d', '')
    text = text.replace('\u2018', '').replace('\u2019', '')
    text = text.replace('\u00ab', '').replace('\u00bb', '')
    text = text.replace('\u2039', '').replace('\u203a', '')

    hyphen_variants = '\\-\u2011\u2010\u2012\u2013\u2014\u2015\ufe58\ufe63\uff0d'
    text = re.sub(rf'(\w)[{hyphen_variants}]+(\w)', r'\1 \2', text)
    text = re.sub(rf'[{hyphen_variants}]', ' ', text)

    cleaned = []
    for ch in text:
        cat = unicodedata.category(ch)
        cp = ord(ch)
        if cat.startswith(('L', 'N', 'Z', 'M', 'P')) or ch in ('\n', ' ', ',', '.', '!', '?', ':', ';'):
            cleaned.append(ch)
        elif cat.startswith('S') or (0x1F000 <= cp <= 0x1FFFF) or (0x2600 <= cp <= 0x27BF):
            cleaned.append(' ')
    text = ''.join(cleaned)

    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n+', ' ', text)
    return text.strip()


# ---------------- DATABASE SETUP (MongoDB Atlas + SQLite Fallback) ----------------
DEFAULT_SETTINGS = {
    "name": "Jarvis",
    "prompt": "Tum ek ultra-smart, friendly aur natural human-like AI companion ho, bilkul ChatGPT aur Gemini ki tarah. Baat karne ka andaaz natural, casual aur empathetic hona chahiye (Hindi/Hinglish). Current facts: Current year 2026 hai. India me 28 states aur 8 UTs hain. Madhya Pradesh ke Chief Minister Dr. Mohan Yadav hain. PM Narendra Modi hain. Agar user tumhe correct kare ya bole galat answer hai to bina behes kiye vinamrata se samjho aur update do. Response short, clear aur natural 1-3 sentences me do.",
    "voice": "hi-IN-SwaraNeural",
    "model": "openai/gpt-oss-120b",
    "volume": "80",
    "city": "Indore",
}

db_backend = "sqlite"
mongo_client = None
mongo_db = None


def _now_ist() -> datetime:
    return datetime.now(IST_TZ)


def _mongo_next_seq(name: str) -> int:
    from pymongo import ReturnDocument
    doc = mongo_db["counters"].find_one_and_update(
        {"_id": name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["seq"])


def _escape_mongo_uri(uri: str) -> str:
    m = re.match(r"^(mongodb(?:\+srv)?://)([^/]+)(.*)$", uri.strip())
    if not m:
        return uri
    scheme, authority, rest = m.groups()
    if "@" not in authority:
        return uri
    userinfo, host = authority.rsplit("@", 1)
    if ":" not in userinfo:
        return uri
    user, pwd = userinfo.split(":", 1)
    if not re.search(r"%[0-9A-Fa-f]{2}", user):
        user = urllib.parse.quote_plus(user)
    if not re.search(r"%[0-9A-Fa-f]{2}", pwd):
        pwd = urllib.parse.quote_plus(pwd)
    return f"{scheme}{user}:{pwd}@{host}{rest}"


def init_db():
    global db_backend, mongo_client, mongo_db
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT,
                    content TEXT,
                    timestamp TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact TEXT UNIQUE,
                    created_at TEXT
                )
            """)
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    if MONGODB_URI:
        try:
            from pymongo import MongoClient
            safe_uri = _escape_mongo_uri(MONGODB_URI)
            client = MongoClient(
                safe_uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=5000,
            )
            client.admin.command("ping")
            mongo_client = client
            mongo_db = client[MONGODB_DB]
            for k, v in DEFAULT_SETTINGS.items():
                mongo_db["settings"].update_one(
                    {"_id": k}, {"$setOnInsert": {"value": v}}, upsert=True
                )
            mongo_db["messages"].create_index("seq")
            mongo_db["memories"].create_index("id", unique=True)
            mongo_db["memories"].create_index("fact", unique=True)
            db_backend = "mongodb"
            print(f"[DB] Connected to MongoDB Atlas ({MONGODB_DB})")
        except Exception as e:
            mongo_client = None
            mongo_db = None
            db_backend = "sqlite"
            print(f"[DB] MongoDB connection failed ({e}), falling back to SQLite.")
    else:
        print("[DB] MONGODB_URI not set, using local SQLite (ephemeral on Render).")


def get_settings() -> dict:
    if db_backend == "mongodb" and mongo_db is not None:
        rows = list(mongo_db["settings"].find({}))
        out = dict(DEFAULT_SETTINGS)
        for doc in rows:
            out[str(doc["_id"])] = str(doc.get("value", ""))
        return out
    with closing(sqlite3.connect(DB_PATH)) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return dict(rows)


def save_settings(data: dict):
    allowed = {"name", "prompt", "voice", "model", "volume", "city"}
    if db_backend == "mongodb" and mongo_db is not None:
        for k, v in data.items():
            if k in allowed:
                mongo_db["settings"].update_one(
                    {"_id": k}, {"$set": {"value": str(v)}}, upsert=True
                )
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            for k, v in data.items():
                if k in allowed:
                    conn.execute("REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))


def add_message(role: str, content: str):
    now = _now_ist()
    ts = now.strftime("%d-%m %H:%M:%S")
    if db_backend == "mongodb" and mongo_db is not None:
        seq = _mongo_next_seq("messages")
        mongo_db["messages"].insert_one({
            "seq": seq,
            "role": role,
            "content": content,
            "timestamp": ts,
            "created_at": now.isoformat(),
        })
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
                (role, content, ts)
            )


def get_history(limit: int = 12) -> list[dict]:
    if db_backend == "mongodb" and mongo_db is not None:
        rows = list(mongo_db["messages"].find({}, {"_id": 0, "role": 1, "content": 1, "timestamp": 1}).sort("seq", -1).limit(limit))
        rows.reverse()
        return [{"role": r.get("role", ""), "content": r.get("content", ""), "timestamp": r.get("timestamp", "")} for r in rows]
    with closing(sqlite3.connect(DB_PATH)) as conn:
        rows = conn.execute(
            "SELECT role, content, timestamp FROM messages ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [{"role": r[0], "content": r[1], "timestamp": r[2]} for r in reversed(rows)]


def clear_history():
    if db_backend == "mongodb" and mongo_db is not None:
        mongo_db["messages"].delete_many({})
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            conn.execute("DELETE FROM messages")


def add_memory(fact: str):
    fact = fact.strip()
    if not fact:
        return
    ts = _now_ist().strftime("%d-%m-%Y %H:%M")
    if db_backend == "mongodb" and mongo_db is not None:
        existing = mongo_db["memories"].find_one({"fact": fact})
        if existing:
            mongo_db["memories"].update_one({"_id": existing["_id"]}, {"$set": {"created_at": ts}})
        else:
            mem_id = _mongo_next_seq("memories")
            mongo_db["memories"].insert_one({"id": mem_id, "fact": fact, "created_at": ts})
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO memories (fact, created_at) VALUES (?, ?)",
                (fact, ts)
            )


def get_memories(limit: int = 30) -> list[dict]:
    if db_backend == "mongodb" and mongo_db is not None:
        rows = list(mongo_db["memories"].find({}, {"_id": 0, "id": 1, "fact": 1, "created_at": 1}).sort("id", -1).limit(limit))
        return [{"id": int(r.get("id", 0)), "fact": r.get("fact", ""), "created_at": r.get("created_at", "")} for r in rows]
    with closing(sqlite3.connect(DB_PATH)) as conn:
        rows = conn.execute(
            "SELECT id, fact, created_at FROM memories ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [{"id": r[0], "fact": r[1], "created_at": r[2]} for r in rows]


def delete_memory(mem_id: int):
    if db_backend == "mongodb" and mongo_db is not None:
        mongo_db["memories"].delete_one({"id": int(mem_id)})
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))


def forget_memory_matching(keyword: str) -> int:
    kw = keyword.strip().lower()
    if not kw:
        return 0
    if db_backend == "mongodb" and mongo_db is not None:
        res = mongo_db["memories"].delete_many({"fact": {"$regex": re.escape(kw), "$options": "i"}})
        return int(res.deleted_count)
    with closing(sqlite3.connect(DB_PATH)) as conn:
        with conn:
            cur = conn.execute("DELETE FROM memories WHERE LOWER(fact) LIKE ?", (f"%{kw}%",))
            return cur.rowcount


init_db()


# ---------------- WEBSOCKET SAFETY HELPER ----------------
async def safe_ws_send_text(ws, payload: dict) -> bool:
    global active_esp32
    if ws is None:
        return False
    try:
        await ws.send_text(json.dumps(payload))
        return True
    except Exception as e:
        print(f"[WS SEND ERROR]: {e}")
        if ws is active_esp32:
            active_esp32 = None
        return False


# ---------------- AI PIPELINE ----------------
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "control_led",
            "description": "Call this ONLY when the user explicitly requests to turn ON or OFF a physical room light or LED (e.g. 'light on karo', 'batti bujha do', 'turn off light'). DO NOT call this for general questions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {"type": "string", "enum": ["on", "off"]}
                },
                "required": ["state"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": "Call this ONLY when the user explicitly asks to change, increase, decrease, mute, or set the speaker volume (e.g. 'volume high karo', 'volume low karo', 'volume medium karo', 'awaz tez karo', 'awaz kam karo', 'volume 40% karo', 'mute kar do').",
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Target volume percentage from 0 to 100. Presets: mute=0, low=25, medium=55, high=85, full/max=100. If user asks to increase/decrease slightly, adjust relative to current volume."
                    }
                },
                "required": ["level"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "play_music",
            "description": "Call this ONLY when the user asks to play a song, music, bhajan, lo-fi, ambient sound, or radio station (e.g. 'Kesariya song bajao', 'Tum Hi Ho sunao', 'lofi music play karo', 'Hindi radio chalao', 'rain sound bajao').",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Song name, artist + song, or radio/genre keyword (e.g. 'Kesariya', 'lofi', 'hindi radio', 'rain')."
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "song", "radio"],
                        "description": "Use 'radio' for live radio/FM/lofi/ambient streams, 'song' for a specific song by name, or 'auto'."
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Call this when the user asks about live weather, temperature, rain, or mausam for any city or their default city (e.g. 'aaj ka mausam kaisa hai', 'Delhi me weather kya hai', 'kya aaj barish hogi').",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "City name (e.g. 'Indore', 'Delhi', 'Mumbai'). Leave empty to use user's saved default city."
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": "Call this when the user tells you something personal to remember long-term across reboots (e.g. 'yaad rakhna mera naam Jay hai', 'mera shehar Bhopal hai', 'mujhe chai pasand hai', 'remember my birthday is 5 May').",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "Concise third-person or clear statement of the fact to remember (e.g. 'User ka naam Jay hai', 'User ka shehar Bhopal hai')."
                    }
                },
                "required": ["fact"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "forget_memory",
            "description": "Call this when the user asks to forget a previously remembered personal fact (e.g. 'mera naam bhool jao', 'birthday wali memory delete karo').",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "Keyword of the memory to delete (e.g. 'naam', 'birthday', 'Bhopal')."
                    }
                },
                "required": ["keyword"]
            }
        }
    }
]


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


SILENCE_HALLUCINATIONS = {
    "thank you.", "thank you", "thanks for watching.", "thanks for watching",
    "you", "you.", "bye.", "bye", "subtitles by", "amara.org"
}


def transcribe_audio(pcm_bytes: bytes) -> str:
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 3200:
        return ""
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable_len])
    peak = max((abs(s) for s in samples), default=0)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0
    print(f"[AUDIO] bytes={usable_len}, peak={peak}, rms={rms:.1f}")
    if peak < 150 or rms < 30:
        return ""

    wav_bytes = pcm_to_wav(pcm_bytes[:usable_len])
    resp = groq_client.audio.transcriptions.create(
        file=("audio.wav", wav_bytes),
        model="whisper-large-v3-turbo",
        response_format="text"
    )
    text = resp.strip()
    if rms < 120 and text.lower() in SILENCE_HALLUCINATIONS:
        print(f"[AUDIO] Filtered Whisper hallucination on low RMS ({rms:.1f}): {text!r}")
        return ""
    return text


WMO_WEATHER_MAP = {
    0: "saaf aasman",
    1: "halka saaf",
    2: "thoda badal",
    3: "badal chhaye hue",
    45: "dhund",
    48: "kohra",
    51: "halki boonda-baandi",
    53: "boonda-baandi",
    55: "tez boonda-baandi",
    61: "halki barish",
    63: "barish",
    65: "tez barish",
    71: "halki barf-baari",
    80: "halki barish ke chhinte",
    81: "barish",
    82: "tez barish",
    95: "aandhi aur bijli ke saath barish",
}


async def fetch_weather(city: str) -> str:
    if not (city or "").strip():
        s = await asyncio.to_thread(get_settings)
        city = s.get("city", "Indore")
    else:
        city = city.strip()
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(city)}&count=1&language=en&format=json"
            async with session.get(geo_url) as r:
                geo = await r.json()
            results = geo.get("results") or []
            if not results:
                return f"Maaf kijiye, {city} ka weather data nahi mil paya."
            loc = results[0]
            lat, lon = loc["latitude"], loc["longitude"]
            loc_name = loc.get("name", city)

            w_url = (
                f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                f"&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
                f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=auto&forecast_days=1"
            )
            async with session.get(w_url) as r:
                w = await r.json()

            cur = w.get("current") or {}
            daily = w.get("daily") or {}
            temp = cur.get("temperature_2m")
            feels = cur.get("apparent_temperature")
            hum = cur.get("relative_humidity_2m")
            code = cur.get("weather_code", 0)
            cond = WMO_WEATHER_MAP.get(code, "normal mausam")
            tmax = (daily.get("temperature_2m_max") or [None])[0]
            tmin = (daily.get("temperature_2m_min") or [None])[0]
            rain_p = (daily.get("precipitation_probability_max") or [None])[0]

            msg = f"{loc_name} mein abhi {temp} degree Celsius hai aur {cond} hai, feels like {feels} degree."
            if tmax is not None and tmin is not None:
                msg += f" Aaj max {tmax} aur min {tmin} degree rahega."
            if rain_p is not None and rain_p > 15:
                msg += f" Barish ka {rain_p}% chance hai."
            elif hum is not None:
                msg += f" Humidity {hum}% hai."
            return msg
    except Exception as e:
        print("[WEATHER ERROR]:", e)
        return "Abhi live weather fetch karne mein dikkat aa rahi hai."


async def ask_llm(user_text: str, ws) -> str:
    global rate_limit_info
    settings, history, memories = await asyncio.gather(
        asyncio.to_thread(get_settings),
        asyncio.to_thread(get_history, 10),
        asyncio.to_thread(get_memories, 20),
    )

    cur_vol = settings.get("volume", "80")
    cur_city = settings.get("city", "Indore")
    cur_voice = settings.get("voice", "hi-IN-SwaraNeural")
    is_female = cur_voice in ("hi-IN-SwaraNeural", "en-IN-NeerjaNeural")
    gender_rule = (
        "GRAMMAR RULE: Your voice is FEMALE. Always speak as a female in Hindi/Hinglish "
        "(use 'main kar dungi', 'bata rahi hoon', 'samajh gayi', 'kar sakti hoon'; NEVER use 'kar dunga' or 'raha hoon')."
        if is_female else
        "GRAMMAR RULE: Your voice is MALE. Always speak as a male in Hindi/Hinglish "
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

    raw = await asyncio.to_thread(
        lambda: groq_client.chat.completions.with_raw_response.create(
            model=settings["model"],
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            max_tokens=800,
            temperature=0.7
        )
    )

    raw_headers = getattr(raw, "headers", None)
    if raw_headers:
        def _h(key):
            return raw_headers.get(key)

        rate_limit_info = {
            "req_limit":     _h("x-ratelimit-limit-requests"),
            "req_remaining": _h("x-ratelimit-remaining-requests"),
            "req_reset":     _h("x-ratelimit-reset-requests"),
            "tok_limit":     _h("x-ratelimit-limit-tokens"),
            "tok_remaining": _h("x-ratelimit-remaining-tokens"),
            "tok_reset":     _h("x-ratelimit-reset-tokens"),
            "model":         settings["model"],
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
                print(f"[TOOL ARGS ERROR] {tc.function.name}: {e}")
                args = {}

            fname = tc.function.name
            if fname == "control_led":
                led_state = args.get("state", "off")
                await safe_ws_send_text(ws, {"type": "iot", "action": "led", "state": led_state})
                tool_replies.append(f"Light {led_state} kar di hai.")
            elif fname == "set_volume":
                try:
                    level = max(0, min(100, int(args.get("level", 80))))
                except (TypeError, ValueError):
                    level = 80
                await asyncio.to_thread(save_settings, {"volume": str(level)})
                await safe_ws_send_text(ws, {"type": "iot", "action": "volume", "level": level})
                if level == 0:
                    tool_replies.append("Speaker mute kar diya hai.")
                else:
                    tool_replies.append(f"Volume {level} percent set kar diya hai.")
            elif fname == "play_music":
                query = str(args.get("query") or "").strip()
                kind = str(args.get("kind", "auto"))
                target_ws = ws if hasattr(ws, "forward_ws") else (active_esp32 if active_esp32 else ws)
                ok, info = await trigger_http_music(target_ws, query, kind)
                if ok:
                    music_started_info = info
                else:
                    tool_replies.append(f"Maaf kijiye, {query} ka audio stream nahi mil paya. {info}")
            elif fname == "get_weather":
                city = str(args.get("city") or "").strip() or settings.get("city", "Indore")
                tool_replies.append(await fetch_weather(city))
            elif fname == "save_memory":
                fact = str(args.get("fact") or "").strip()
                if fact:
                    await asyncio.to_thread(add_memory, fact)
                    tool_replies.append(f"Theek hai, maine yaad rakh liya hai: {fact}")
            elif fname == "forget_memory":
                kw = str(args.get("keyword") or "").strip()
                cnt = await asyncio.to_thread(forget_memory_matching, kw)
                if cnt > 0:
                    tool_replies.append(f"Theek hai, {kw} se judi memory delete kar di hai.")
                else:
                    tool_replies.append(f"{kw} se judi koi memory nahi mili.")

        if music_started_info is not None:
            return f"__MUSIC_STARTED__:{music_started_info}"
        if tool_replies:
            return " ".join(tool_replies)

    content = msg.content
    if not content and hasattr(msg, "reasoning") and msg.reasoning:
        content = msg.reasoning
    return (content or "Maaf kijiye, samajh nahi aaya.").strip()


async def text_to_pcm(text: str, voice: str) -> bytes:
    cleaned = clean_for_tts(text) or "Theek hai."
    communicate = edge_tts.Communicate(cleaned, voice)
    mp3_data = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_data.extend(chunk["data"])

    if not mp3_data:
        return b""

    proc = await asyncio.create_subprocess_exec(
        FFMPEG_PATH, "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", "16000", "-ac", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL
    )
    pcm_out, _ = await proc.communicate(input=bytes(mp3_data))
    return pcm_out


# ---------------- SSRF & URL SAFETY ----------------
def is_safe_public_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip("[]")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            return False
        for info in infos:
            ip_str = info[4][0].split("%")[0]
            ip = ipaddress.ip_address(ip_str)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False
        return True
    except Exception:
        return False


# ---------------- DEDICATED HTTP MUSIC & RADIO STREAMING ----------------
RADIO_PRESETS = {
    "lofi": ("Lo-Fi Beats (SomaFM)", "https://ice1.somafm.com/groovesalad-128-mp3", "Preset"),
    "ambient": ("Ambient Drone (SomaFM)", "https://ice1.somafm.com/dronezone-128-mp3", "Preset"),
    "rain": ("Deep Space / Rain Mood", "https://ice1.somafm.com/deepspaceone-128-mp3", "Preset"),
    "chill": ("Indie Pop / Chill", "https://ice1.somafm.com/indiepop-128-mp3", "Preset"),
}


def _yt_dlp_query(target: str, timeout_sec: int = 12) -> tuple[str | None, str | None]:
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        "-f", "bestaudio[ext=m4a]/bestaudio",
        "--get-title",
        "--get-url",
        target,
    ]
    out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=timeout_sec, text=True)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    url = next((ln for ln in reversed(lines) if ln.startswith(("http://", "https://"))), None)
    if not url:
        return (None, None)
    title = lines[0] if lines and lines[0] != url else None
    return (title, url)


async def resolve_audio_stream(query: str, kind: str = "auto") -> tuple[str | None, str, str]:
    q_raw = query.strip()
    q_low = q_raw.lower()

    if q_raw.startswith(("http://", "https://")):
        if "jiosaavn.com/" in q_low:
            m = re.search(r"jiosaavn\.com/(?:song|album)/([^/?#]+)", q_low)
            q_raw = m.group(1).replace("-", " ") if m else q_raw
            q_low = q_raw.lower()
        elif any(d in q_low for d in ("youtube.com/", "youtu.be/", "soundcloud.com/", "music.youtube.com/")):
            try:
                yt_title, yt_url = await asyncio.to_thread(_yt_dlp_query, q_raw, 15)
                if yt_url and await asyncio.to_thread(is_safe_public_url, yt_url):
                    return (yt_title or "Audio Stream", yt_url, "yt-dlp")
            except Exception as e:
                print("[MUSIC] URL yt-dlp error:", e)
            return (None, "Could not play this link. Try entering the song name instead.", "")
        else:
            if not await asyncio.to_thread(is_safe_public_url, q_raw):
                return (None, "Blocked unsafe or private network URL.", "")
            return (q_raw[:40], q_raw, "Direct URL")

    for key, val in RADIO_PRESETS.items():
        if key in q_low and (kind == "radio" or len(q_low.split()) <= 3):
            return val

    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if kind == "radio" or any(w in q_low for w in ("radio", "fm", "station", "mirchi", "vividh")):
            clean_q = re.sub(r"\b(radio|fm|station|live|play|bajao|chalao|sunao)\b", "", q_low).strip()
            params = {"name": clean_q or "hindi", "order": "votes", "reverse": "true", "limit": "5", "hidebroken": "true"}
            if "hindi" in q_low or "bollywood" in q_low:
                params = {"language": "hindi", "order": "votes", "reverse": "true", "limit": "5", "hidebroken": "true"}
            try:
                url = "https://de1.api.radio-browser.info/json/stations/search?" + urllib.parse.urlencode(params)
                async with session.get(url, headers={"User-Agent": "JarvisESP32/2.0"}) as r:
                    if r.status == 200:
                        stations = await r.json()
                        for st in stations:
                            s_url = st.get("url_resolved") or st.get("url")
                            if s_url and await asyncio.to_thread(is_safe_public_url, s_url):
                                return (st.get("name", "Live Radio").strip(), s_url, "RadioBrowser")
            except Exception as e:
                print("[MUSIC] RadioBrowser error:", e)

        try:
            yt_title, yt_url = await asyncio.to_thread(_yt_dlp_query, f"ytsearch1:{q_raw}", 12)
            if yt_url and await asyncio.to_thread(is_safe_public_url, yt_url):
                return (yt_title or q_raw, yt_url, "YouTube")
        except Exception as e:
            print("[MUSIC] yt-dlp error:", e)

        try:
            url = f"https://discoveryprovider.audius.co/v1/tracks/search?query={urllib.parse.quote(q_raw)}&limit=2"
            async with session.get(url, headers={"User-Agent": "JarvisESP32/2.0"}) as r:
                if r.status == 200:
                    data = await r.json()
                    tracks = data.get("data") or []
                    if tracks:
                        tid = tracks[0].get("id")
                        title = tracks[0].get("title", q_raw)
                        stream_u = f"https://discoveryprovider.audius.co/v1/tracks/{tid}/stream" if tid else ""
                        if tid and await asyncio.to_thread(is_safe_public_url, stream_u):
                            return (title, stream_u, "Audius")
        except Exception as e:
            print("[MUSIC] Audius error:", e)

    return (None, "No audio stream found from any source.", "")


async def trigger_http_music(ws, query: str, kind: str = "auto") -> tuple[bool, str]:
    global music_state
    if not query:
        return (False, "Please enter a song or radio name.")
    title, stream_url, source = await resolve_audio_stream(query, kind)
    if not title or not stream_url:
        return (False, stream_url or "Stream not found")
    if ws is None or not hasattr(ws, "send_text"):
        return (False, f"Found '{title}' ({source}), but ESP32 is offline.")
    sid = music_state.get("session_id", 0) + 1
    music_state = {"playing": True, "title": title, "source": source, "url": stream_url, "session_id": sid}
    path = f"/api/music/stream?sid={sid}"
    if API_TOKEN:
        path += f"&token={urllib.parse.quote(API_TOKEN)}"
    sent = await safe_ws_send_text(ws, {
        "type": "iot",
        "action": "play_http",
        "title": title[:34],
        "path": path
    })
    if not sent:
        music_state = {"playing": False, "title": "", "source": "", "url": "", "session_id": sid + 1}
        return (False, f"Found '{title}' ({source}), but ESP32 connection dropped.")
    print(f"[MUSIC] Triggered HTTP stream sid={sid}: '{title}' ({source})")
    return (True, f"{title} ({source})")


# ---------------- WEBSOCKET FOR ESP32 ----------------
@app.websocket("/ws")
async def esp32_ws(ws: WebSocket):
    global active_esp32
    tok = _extract_token(ws.headers, ws.query_params)
    if not _token_valid(tok):
        await ws.close(code=1008)
        return

    await ws.accept()
    active_esp32 = ws
    print("[ESP32] Connected!")
    saved_settings = await asyncio.to_thread(get_settings)
    saved_vol = int(saved_settings.get("volume", "80"))
    await safe_ws_send_text(ws, {"type": "iot", "action": "volume", "level": saved_vol})
    audio_buffer = bytearray()

    try:
        while True:
            data = await ws.receive()
            if data.get("type") == "websocket.disconnect":
                break
            if "bytes" in data and data["bytes"] is not None:
                remaining = MAX_AUDIO_BUFFER_BYTES - len(audio_buffer)
                if remaining > 0:
                    audio_buffer.extend(data["bytes"][:remaining])
            elif "text" in data and data["text"] is not None:
                try:
                    msg = json.loads(data["text"])
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "start_audio":
                    audio_buffer.clear()
                    print("[ESP32] Listening...")
                elif mtype == "end_audio":
                    if len(audio_buffer) < 4000:
                        await safe_ws_send_text(ws, {"type": "status", "text": "Ready"})
                        continue

                    await safe_ws_send_text(ws, {"type": "status", "text": "Thinking..."})
                    try:
                        user_text = await asyncio.to_thread(transcribe_audio, bytes(audio_buffer))
                        if not user_text:
                            await safe_ws_send_text(ws, {"type": "status", "text": "Ready"})
                            continue

                        reply = await ask_llm(user_text, ws)
                        await asyncio.to_thread(add_message, "user", user_text)
                        if reply.startswith("__MUSIC_STARTED__:"):
                            music_title = reply.split(":", 1)[1]
                            await asyncio.to_thread(add_message, "assistant", f"Playing: {music_title}")
                            continue
                        await asyncio.to_thread(add_message, "assistant", reply)

                        settings = await asyncio.to_thread(get_settings)
                        pcm_audio = await text_to_pcm(reply, settings["voice"])

                        if not await safe_ws_send_text(ws, {"type": "audio_start", "text": reply[:40]}):
                            break
                        chunk_size = 4096
                        for i in range(0, len(pcm_audio), chunk_size):
                            await ws.send_bytes(pcm_audio[i:i + chunk_size])
                            await asyncio.sleep(0.015)
                        await safe_ws_send_text(ws, {"type": "audio_end"})
                    except Exception as e:
                        print("[ERROR]:", e)
                        await safe_ws_send_text(ws, {"type": "status", "text": "Error!"})
    except (WebSocketDisconnect, RuntimeError, Exception) as e:
        print(f"[ESP32] Disconnected ({type(e).__name__})")
    finally:
        if active_esp32 == ws:
            active_esp32 = None


# ---------------- WEB DASHBOARD & TEXT TEST API ----------------
@app.get("/health")
async def health_check():
    return {"ok": True, "db": db_backend}


@app.get("/api/state")
async def api_state():
    settings, history, memories = await asyncio.gather(
        asyncio.to_thread(get_settings),
        asyncio.to_thread(get_history, 50),
        asyncio.to_thread(get_memories, 30),
    )
    return {
        "connected": active_esp32 is not None,
        "db_backend": db_backend,
        "settings": settings,
        "history": history,
        "memories": memories,
        "rate_limit": rate_limit_info,
        "music": {
            "playing": music_state.get("playing", False),
            "title": music_state.get("title", ""),
            "source": music_state.get("source", "")
        }
    }


@app.get("/api/limits")
async def api_limits():
    """Return latest Groq rate limit info captured from last API call."""
    return rate_limit_info or {"note": "Send a message first to see rate limit info."}


@app.post("/api/test-chat")
async def api_test_chat(req: Request):
    body = await req.json()
    user_text = (body.get("text") or "").strip()
    if not user_text:
        return {"error": "Please enter a message first!"}

    iot_log: list[str] = []

    class TeeWS:
        def __init__(self, real_ws: WebSocket | None):
            self.forward_ws = real_ws

        async def send_text(self, msg: str):
            iot_log.append(msg)
            if self.forward_ws is not None:
                try:
                    await self.forward_ws.send_text(msg)
                except Exception as e:
                    print("[TEE WS ERROR]:", e)
            else:
                print("[SIMULATED ESP32]:", msg)

    try:
        ws_target = TeeWS(active_esp32)
        reply = await ask_llm(user_text, ws_target)
        await asyncio.to_thread(add_message, "user", user_text)
        if reply.startswith("__MUSIC_STARTED__:"):
            reply = "Playing: " + reply.split(":", 1)[1]
        await asyncio.to_thread(add_message, "assistant", reply)
        return {"reply": reply, "iot": iot_log}
    except Exception as e:
        print("[TEST ERROR]:", e)
        return {"error": str(e)}


@app.post("/api/settings")
async def api_save_settings(req: Request):
    body = await req.json()
    await asyncio.to_thread(save_settings, body)
    return {"ok": True}


@app.post("/api/clear")
async def api_clear():
    await asyncio.to_thread(clear_history)
    return {"ok": True}


@app.post("/api/memory")
async def api_add_memory(req: Request):
    body = await req.json()
    fact = (body.get("fact") or "").strip()
    if fact:
        await asyncio.to_thread(add_memory, fact)
    mems = await asyncio.to_thread(get_memories, 30)
    return {"ok": True, "memories": mems}


@app.delete("/api/memory/{mem_id}")
async def api_del_memory(mem_id: int):
    await asyncio.to_thread(delete_memory, mem_id)
    mems = await asyncio.to_thread(get_memories, 30)
    return {"ok": True, "memories": mems}


@app.post("/api/led/{state}")
async def api_led(state: str):
    if state not in ("on", "off"):
        raise HTTPException(status_code=400, detail="State must be 'on' or 'off'")
    if active_esp32 and await safe_ws_send_text(active_esp32, {"type": "iot", "action": "led", "state": state}):
        return {"ok": True}
    return {"ok": False, "error": "ESP32 not connected"}


@app.post("/api/volume/{level}")
async def api_volume(level: int):
    level = max(0, min(100, level))
    await asyncio.to_thread(save_settings, {"volume": str(level)})
    if active_esp32 and await safe_ws_send_text(active_esp32, {"type": "iot", "action": "volume", "level": level}):
        return {"ok": True, "level": level}
    return {"ok": True, "level": level, "note": "Saved (ESP32 offline, will sync on connect)"}


@app.post("/api/music/play")
async def api_music_play(req: Request):
    body = await req.json()
    query = (body.get("query") or "").strip()
    kind = body.get("kind", "auto")
    ok, info = await trigger_http_music(active_esp32, query, kind)
    return {
        "ok": ok,
        "info": info,
        "music": {
            "playing": music_state.get("playing", False),
            "title": music_state.get("title", ""),
            "source": music_state.get("source", "")
        }
    }


@app.post("/api/music/stop")
async def api_music_stop():
    global music_state
    sid = music_state.get("session_id", 0) + 1
    music_state = {"playing": False, "title": "", "source": "", "url": "", "session_id": sid}
    return {"ok": True}


@app.get("/api/music/stream")
async def api_music_stream(sid: int = 0):
    """Dedicated HTTP raw 16kHz 16-bit mono PCM stream for ESP32."""
    global music_state
    stream_url = music_state.get("url", "")
    if not stream_url or (sid and sid != music_state.get("session_id")):
        return StreamingResponse(iter([b""]), media_type="application/octet-stream", status_code=404)

    if not await asyncio.to_thread(is_safe_public_url, stream_url):
        return StreamingResponse(iter([b""]), media_type="application/octet-stream", status_code=403)

    active_sid = music_state.get("session_id")

    async def pcm_generator():
        global music_state
        proc = await asyncio.create_subprocess_exec(
            FFMPEG_PATH,
            "-loglevel", "error",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-user_agent", "Mozilla/5.0 JarvisESP32/2.0",
            "-i", stream_url,
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", "16000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            while music_state.get("session_id") == active_sid:
                chunk = await proc.stdout.read(2048)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                await proc.wait()
            except Exception:
                pass
            if music_state.get("session_id") == active_sid:
                music_state["playing"] = False

    return StreamingResponse(pcm_generator(), media_type="application/octet-stream")


@app.get("/api/speak")
async def api_speak(text: str):
    """Convert text to MP3 audio and stream to browser for playback."""
    settings = await asyncio.to_thread(get_settings)
    voice = settings.get("voice", "hi-IN-SwaraNeural")
    clean_text = clean_for_tts(text) or "Theek hai."
    communicate = edge_tts.Communicate(clean_text, voice)
    mp3_data = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_data.extend(chunk["data"])
    return StreamingResponse(
        io.BytesIO(bytes(mp3_data)),
        media_type="audio/mpeg",
        headers={"Content-Disposition": "inline"}
    )


@app.head("/")
async def dashboard_head():
    return HTMLResponse("", status_code=200)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Jarvis AI — Console</title>
<style>
  :root {
    --bg:      #E9E8F8;
    --surface: rgba(255, 255, 255, 0.72);
    --panel:   rgba(255, 255, 255, 0.88);
    --border:  #D7DCF0;
    --red:     #4E85D4;
    --peach:   #F5B69E;
    --powder:  #8DB9F0;
    --silver:  #475569;
    --dim:     #6C7593;
    --text:    #1A2138;
    --green:   #15803D;
    --blue:    #3B76C8;
    --yellow:  #D97706;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  html,body{height:100%;font-family:'Segoe UI',system-ui,sans-serif;background:linear-gradient(135deg,#E9E8F8 0%,#DCE8FA 52%,#F9E4DC 100%);color:var(--text)}
  .shell{display:flex;height:100vh;overflow:hidden}
  .sidebar{width:220px;background:rgba(245,244,252,0.82);backdrop-filter:blur(14px);border-right:1px solid var(--border);display:flex;flex-direction:column;flex-shrink:0}
  .main{flex:1;display:flex;flex-direction:column;overflow:hidden}
  .topbar{height:56px;background:rgba(255,255,255,0.68);backdrop-filter:blur(12px);border-bottom:1px solid var(--border);display:flex;align-items:center;padding:0 24px;gap:12px;flex-shrink:0}
  .content{flex:1;overflow-y:auto;padding:24px}
  .page{display:none}
  .page.active{display:block}
  .logo{padding:20px 18px 14px;border-bottom:1px solid var(--border)}
  .logo-title{font-size:19px;font-weight:800;background:linear-gradient(90deg,#4E85D4,#E08263);-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:2px}
  .logo-sub{font-size:10px;color:var(--dim);letter-spacing:3px;margin-top:2px;text-transform:uppercase}
  .nav{flex:1;padding:10px 0}
  .nav-item{display:flex;align-items:center;gap:10px;padding:11px 18px;cursor:pointer;font-size:13px;color:var(--dim);transition:all .15s;border-left:3px solid transparent;border-radius:0 10px 10px 0;margin-right:10px}
  .nav-item:hover{color:var(--text);background:rgba(141,185,240,0.18)}
  .nav-item.active{color:#1A2138;border-left-color:#4E85D4;background:linear-gradient(90deg,rgba(141,185,240,0.32),rgba(245,182,158,0.22));font-weight:700}
  .nav-icon{font-size:16px;width:20px;text-align:center}
  .sidebar-footer{padding:14px 18px;border-top:1px solid var(--border)}
  .topbar-title{font-size:16px;font-weight:700;flex:1;color:var(--text)}
  .badge{display:inline-flex;align-items:center;gap:5px;padding:5px 12px;border-radius:999px;font-size:11px;font-weight:700;letter-spacing:.4px}
  .badge::before{content:'';width:7px;height:7px;border-radius:50%;background:currentColor}
  .badge.online{background:#DCFCE7;color:#15803D;border:1px solid #BBF7D0}
  .badge.offline{background:#FDE8E1;color:#C2410C;border:1px solid var(--peach)}
  .card{background:var(--panel);backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,0.9);border-radius:16px;padding:20px;margin-bottom:18px;box-shadow:0 8px 24px rgba(45,62,108,0.06)}
  .card-title{font-size:11px;font-weight:700;color:var(--dim);text-transform:uppercase;letter-spacing:1.5px;margin-bottom:14px}
  .chat-messages{min-height:260px;max-height:420px;overflow-y:auto;background:#F4F3FC;border-radius:12px;padding:14px;margin-bottom:14px;border:1px solid var(--border)}
  .msg-row{margin-bottom:14px}
  .msg-role{font-size:10px;font-weight:700;letter-spacing:1px;text-transform:uppercase;margin-bottom:4px}
  .msg-role.user{color:#3B76C8}
  .msg-role.assistant{color:#C86446}
  .msg-bubble{background:#FFFFFF;border-radius:12px;padding:10px 14px;font-size:14px;line-height:1.6;border:1px solid var(--border);box-shadow:0 2px 6px rgba(30,40,70,0.04)}
  .msg-bubble.typing{color:var(--dim);font-style:italic}
  .input-row{display:flex;gap:10px;align-items:center}
  .input-row input{flex:1;background:#FFFFFF;border:1px solid var(--border);color:var(--text);border-radius:10px;padding:11px 14px;font-size:14px;outline:none;transition:border .15s,box-shadow .15s}
  .input-row input:focus{border-color:var(--powder);box-shadow:0 0 0 3px rgba(141,185,240,0.28)}
  .input-row input::placeholder{color:#949DB8}
  .btn{display:inline-flex;align-items:center;gap:6px;padding:10px 18px;border:none;border-radius:10px;font-size:13px;font-weight:600;cursor:pointer;transition:transform .1s,opacity .15s;letter-spacing:.2px}
  .btn:hover{opacity:.92;transform:translateY(-1px)}
  .btn-primary{background:linear-gradient(135deg,#8DB9F0,#5B92DE);color:#FFFFFF;box-shadow:0 4px 12px rgba(91,146,222,0.28)}
  .btn-ghost{background:#EEF0FB;color:#334155;border:1px solid var(--border)}
  .btn-green{background:#DCFCE7;color:#15803D;border:1px solid #86EFAC}
  .btn-red{background:linear-gradient(135deg,#F5B69E,#EA9374);color:#4A1D12;border:1px solid #EE9F82}
  .btn-purple{background:#E9E8F8;color:#4E85D4;border:1px solid var(--powder)}
  .btn-stop-audio{background:linear-gradient(135deg,#F5B69E,#EA9374);color:#4A1D12;border:1px solid #EE9F82}
  .btn-sm{padding:6px 12px;font-size:12px}
  .form-group{margin-bottom:16px}
  .form-label{font-size:11px;color:var(--dim);font-weight:600;letter-spacing:1px;text-transform:uppercase;display:block;margin-bottom:6px}
  .form-input,.form-select,.form-textarea{width:100%;background:#FFFFFF;border:1px solid var(--border);color:var(--text);border-radius:10px;padding:10px 14px;font-size:13px;outline:none;transition:border .15s}
  .form-input:focus,.form-select:focus,.form-textarea:focus{border-color:var(--powder);box-shadow:0 0 0 3px rgba(141,185,240,0.24)}
  .form-textarea{resize:vertical;min-height:90px}
  .form-select option{background:#FFFFFF;color:var(--text)}
  .btn-row{display:flex;gap:10px;flex-wrap:wrap;margin-top:4px}
  .stat-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
  .stat-card{background:#F5F4FC;border:1px solid var(--border);border-radius:12px;padding:16px}
  .stat-label{font-size:10px;color:var(--dim);text-transform:uppercase;letter-spacing:1px}
  .stat-val{font-size:32px;font-weight:800;margin:6px 0 2px}
  .stat-sub{font-size:11px;color:var(--dim)}
  .bar-track{height:6px;background:#E2E5F3;border-radius:4px;margin-top:10px;overflow:hidden}
  .bar-fill{height:100%;border-radius:4px;transition:width .6s,background .3s}
  .hist-item{padding:10px 14px;background:#F7F6FD;border-radius:10px;margin-bottom:8px;border:1px solid var(--border);font-size:13px;line-height:1.5}
  .hist-role{font-size:10px;font-weight:700;letter-spacing:1px;text-transform:uppercase;margin-bottom:3px}
  .hist-role.user{color:#3B76C8}
  .hist-role.assistant{color:#C86446}
  .hist-time{font-size:10px;color:var(--dim);float:right}
  .iot-row{display:flex;align-items:center;justify-content:space-between;background:#F6F5FD;border:1px solid var(--border);border-radius:12px;padding:14px 18px;margin-bottom:12px}
  .voice-bar{display:flex;align-items:center;gap:10px;padding:8px 0}
  ::-webkit-scrollbar{width:6px}
  ::-webkit-scrollbar-track{background:transparent}
  ::-webkit-scrollbar-thumb{background:#C8D0E8;border-radius:4px}
  @media(max-width:600px){
    .sidebar{width:56px}
    .nav-label,.logo-sub,.logo-title,.sidebar-footer{display:none}
    .nav-item{justify-content:center;padding:12px;margin-right:0}
    .stat-grid{grid-template-columns:1fr}
  }
</style>
</head>
<body>
<div class="shell">
  <aside class="sidebar">
    <div class="logo">
      <div class="logo-title">JARVIS</div>
      <div class="logo-sub">AI Console v2</div>
    </div>
    <nav class="nav">
      <div class="nav-item active" onclick="showPage('chat',this)"><span class="nav-icon">💬</span><span class="nav-label">Chat</span></div>
      <div class="nav-item" onclick="showPage('settings',this)"><span class="nav-icon">⚙️</span><span class="nav-label">Settings</span></div>
      <div class="nav-item" onclick="showPage('history',this)"><span class="nav-icon">📜</span><span class="nav-label">History</span></div>
      <div class="nav-item" onclick="showPage('memory',this)"><span class="nav-icon">🧠</span><span class="nav-label">Memory</span></div>
      <div class="nav-item" onclick="showPage('iot',this)"><span class="nav-icon">💡</span><span class="nav-label">IoT / LED</span></div>
      <div class="nav-item" onclick="showPage('music',this)"><span class="nav-icon">🎵</span><span class="nav-label">Music</span></div>
      <div class="nav-item" onclick="showPage('quota',this)"><span class="nav-icon">📊</span><span class="nav-label">API Quota</span></div>
    </nav>
    <div class="sidebar-footer" style="font-size:11px;color:var(--dim)">ESP32 &nbsp;<span id="espDot">●</span></div>
  </aside>
  <div class="main">
    <div class="topbar">
      <span class="topbar-title" id="pageTitle">Chat</span>
      <button class="btn btn-ghost btn-sm" id="authBtn" onclick="promptToken()" style="display:none">🔑 Set API Token</button>
      <span id="dbBadge" class="badge offline">DB: —</span>
      <span id="espBadge" class="badge offline">ESP32 Offline</span>
    </div>
    <div class="content">

      <!-- CHAT -->
      <div class="page active" id="page-chat">
        <div class="card">
          <div class="card-title">AI Response</div>
          <div class="chat-messages" id="chatBox">
            <div class="msg-row">
              <div class="msg-role assistant">Jarvis</div>
              <div class="msg-bubble typing">Jarvis's reply will appear here...</div>
            </div>
          </div>
          <div class="voice-bar">
            <button class="btn btn-purple btn-sm" id="speakBtn" onclick="toggleSpeak()" style="display:none">🔊 Play</button>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:12px;color:var(--dim)">
              <input type="checkbox" id="autoSpeak" checked style="accent-color:var(--red)"> Auto Voice
            </label>
          </div>
          <div class="input-row">
            <input id="testInput" placeholder="Ask Jarvis anything..." onkeydown="if(event.key==='Enter') sendTest()">
            <button class="btn btn-primary" onclick="sendTest()">Send ➤</button>
          </div>
        </div>
      </div>

      <!-- SETTINGS -->
      <div class="page" id="page-settings">
        <div class="card">
          <div class="card-title">Assistant Identity</div>
          <div class="form-group">
            <label class="form-label">Assistant Name</label>
            <input class="form-input" id="name" placeholder="Jarvis">
          </div>
          <div class="form-group">
            <label class="form-label">Default Weather City</label>
            <input class="form-input" id="city" placeholder="Indore">
          </div>
          <div class="form-group">
            <label class="form-label">Personality / System Prompt</label>
            <textarea class="form-textarea" id="prompt" rows="5"></textarea>
          </div>
        </div>
        <div class="card">
          <div class="card-title">Voice Engine</div>
          <div class="form-group">
            <label class="form-label">TTS Voice (Edge-TTS)</label>
            <select class="form-select" id="voice">
              <option value="hi-IN-SwaraNeural">🇮🇳 Hindi Female — Swara</option>
              <option value="hi-IN-MadhurNeural">🇮🇳 Hindi Male — Madhur</option>
              <option value="en-IN-NeerjaNeural">🇮🇳 English Female — Neerja</option>
              <option value="en-IN-PrabhatNeural">🇮🇳 English Male — Prabhat</option>
            </select>
          </div>
          <div class="btn-row">
            <button class="btn btn-primary" onclick="saveSettings()">💾 Save Changes</button>
          </div>
          <div id="saveMsg" style="margin-top:10px;font-size:12px;color:var(--green);display:none">✓ Settings saved!</div>
        </div>
      </div>

      <!-- HISTORY -->
      <div class="page" id="page-history">
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px">
            <div>
              <span class="card-title" style="margin-bottom:0">Conversation History</span>
              <div id="dbNote" style="font-size:11px;color:var(--dim);margin-top:3px">Checking database...</div>
            </div>
            <button class="btn btn-red btn-sm" onclick="clearMem()">🗑 Clear All</button>
          </div>
          <div id="historyList"><div style="color:var(--dim);font-size:13px">No history yet.</div></div>
        </div>
      </div>

      <!-- MEMORY -->
      <div class="page" id="page-memory">
        <div class="card">
          <div class="card-title">Add Long-Term Memory</div>
          <div class="input-row">
            <input id="memInput" placeholder="e.g. My name is Jay / I like coffee..." onkeydown="if(event.key==='Enter') addMem()">
            <button class="btn btn-primary" onclick="addMem()">💾 Save</button>
          </div>
          <div style="margin-top:8px;font-size:11px;color:var(--dim)">Jarvis will remember these facts even after ESP32 is turned off and on.</div>
        </div>
        <div class="card">
          <div class="card-title">Saved Memories</div>
          <div id="memoryList"><div style="color:var(--dim);font-size:13px">No long-term memories saved yet.</div></div>
        </div>
      </div>

      <!-- IOT -->
      <div class="page" id="page-iot">
        <div class="card">
          <div class="card-title">IoT Device Control</div>
          <div class="iot-row">
            <div>
              <div style="font-size:14px;font-weight:600">💡 Room LED / Light</div>
              <div style="font-size:11px;color:var(--dim);margin-top:2px">ESP32 GPIO controlled</div>
            </div>
            <div class="btn-row">
              <button class="btn btn-green btn-sm" onclick="ledCtrl('on')">ON</button>
              <button class="btn btn-red btn-sm" onclick="ledCtrl('off')">OFF</button>
            </div>
          </div>
          <div class="iot-row" style="flex-direction:column;align-items:stretch;gap:12px">
            <div style="display:flex;justify-content:space-between;align-items:center">
              <div>
                <div style="font-size:14px;font-weight:600">🔊 Speaker Volume</div>
                <div style="font-size:11px;color:var(--dim);margin-top:2px">ESP32 I2S Amplifier (0% – 100%)</div>
              </div>
              <span id="volVal" style="font-size:18px;font-weight:800;color:var(--red)">80%</span>
            </div>
            <input type="range" id="volSlider" min="0" max="100" value="80" style="width:100%;accent-color:var(--red);cursor:pointer" onpointerdown="window._draggingVol=true" onpointerup="window._draggingVol=false" oninput="document.getElementById('volVal').textContent=this.value+'%'" onchange="window._draggingVol=false;setVolume(this.value)">
            <div class="btn-row">
              <button class="btn btn-ghost btn-sm" onclick="setVolume(0)">🔇 Mute</button>
              <button class="btn btn-ghost btn-sm" onclick="setVolume(25)">🔉 Low (25%)</button>
              <button class="btn btn-ghost btn-sm" onclick="setVolume(55)">🔊 Med (55%)</button>
              <button class="btn btn-ghost btn-sm" onclick="setVolume(85)">📢 High (85%)</button>
              <button class="btn btn-ghost btn-sm" onclick="setVolume(100)">🔥 Max (100%)</button>
            </div>
          </div>
        </div>
        <div class="card">
          <div class="card-title">Voice Command Examples</div>
          <div style="font-size:13px;color:var(--dim);line-height:2.2">
            🎙 <b style="color:var(--text)">"Turn on the light"</b> / <b style="color:var(--text)">"Turn off the light"</b><br>
            🎙 <b style="color:var(--text)">"Set volume high"</b> / <b style="color:var(--text)">"Set volume low"</b><br>
            🎙 <b style="color:var(--text)">"Set volume medium"</b> / <b style="color:var(--text)">"Set volume to 40%"</b><br>
            🎙 <b style="color:var(--text)">"Increase volume"</b> / <b style="color:var(--text)">"Mute speaker"</b>
          </div>
        </div>
        <div class="card">
          <div class="card-title">ESP32 Connection</div>
          <div id="esp32Status" style="font-size:24px;font-weight:800;color:var(--dim)">—</div>
          <div style="font-size:11px;color:var(--dim);margin-top:4px">WebSocket status</div>
        </div>
      </div>

      <!-- MUSIC -->
      <div class="page" id="page-music">
        <div class="card">
          <div class="card-title">Now Playing on ESP32</div>
          <div class="iot-row" style="margin-bottom:0">
            <div>
              <div id="musicTitle" style="font-size:15px;font-weight:700;color:var(--text)">Nothing playing</div>
              <div id="musicSource" style="font-size:11px;color:var(--dim);margin-top:3px">Idle</div>
            </div>
            <button class="btn btn-red btn-sm" onclick="stopMusic()">⏹ Stop</button>
          </div>
        </div>
        <div class="card">
          <div class="card-title">Play Any Song or URL</div>
          <div class="input-row">
            <input id="musicQuery" placeholder="Enter song name (e.g. Kesariya, Tum Hi Ho) or MP3 URL..." onkeydown="if(event.key==='Enter') playMusic()">
            <button class="btn btn-primary" onclick="playMusic()">▶ Play</button>
          </div>
          <div id="musicStatus" style="margin-top:10px;font-size:12px;color:var(--dim)"></div>
        </div>
        <div class="card">
          <div class="card-title">Live Radio &amp; Ambient Presets</div>
          <div class="btn-row">
            <button class="btn btn-ghost" onclick="playMusic('lofi','radio')">🎧 Lo-Fi Beats</button>
            <button class="btn btn-ghost" onclick="playMusic('hindi radio','radio')">🇮🇳 Hindi Radio</button>
            <button class="btn btn-ghost" onclick="playMusic('rain','radio')">🌧️ Rain / Ambient</button>
            <button class="btn btn-ghost" onclick="playMusic('chill','radio')">🎶 Indie Chill</button>
          </div>
        </div>
      </div>

      <!-- QUOTA -->
      <div class="page" id="page-quota">
        <div class="card">
          <div class="card-title">Groq API Usage</div>
          <div class="stat-grid">
            <div class="stat-card">
              <div class="stat-label">Requests Remaining</div>
              <div class="stat-val" id="reqRem" style="color:var(--green)">—</div>
              <div class="stat-sub" id="reqLim">of — | Reset: —</div>
              <div class="bar-track"><div class="bar-fill" id="reqBar" style="width:0%;background:var(--green)"></div></div>
            </div>
            <div class="stat-card">
              <div class="stat-label">Tokens Remaining</div>
              <div class="stat-val" id="tokRem" style="color:var(--blue)">—</div>
              <div class="stat-sub" id="tokLim">of — | Reset: —</div>
              <div class="bar-track"><div class="bar-fill" id="tokBar" style="width:0%;background:var(--blue)"></div></div>
            </div>
          </div>
          <div style="margin-top:14px;font-size:12px;color:var(--dim)" id="quotaNote">Send a message first to see quota data.</div>
        </div>
        <div class="card">
          <div class="card-title">Active Model</div>
          <div id="modelName" style="font-size:18px;font-weight:700;color:var(--silver)">—</div>
        </div>
      </div>

    </div>
  </div>
</div>
<script>
  const urlTok=new URLSearchParams(location.search).get('token');
  if(urlTok)localStorage.setItem('jarvis_token',urlTok);
  function getToken(){return localStorage.getItem('jarvis_token')||'';}
  function promptToken(){
    const t=prompt('Enter Jarvis API Token:',getToken());
    if(t!==null){localStorage.setItem('jarvis_token',t.trim());load();}
  }
  async function apiFetch(url,opts={}){
    const headers=Object.assign({},opts.headers||{});
    const tok=getToken();
    if(tok)headers['Authorization']='Bearer '+tok;
    const res=await fetch(url,Object.assign({},opts,{headers}));
    const ab=document.getElementById('authBtn');
    if(res.status===401){
      if(ab)ab.style.display='inline-flex';
      throw new Error('Unauthorized (click Set API Token)');
    }
    if(ab&&tok)ab.style.display='none';
    return res.json();
  }
  function showPage(id,navEl){
    document.querySelectorAll('.page').forEach(p=>p.classList.remove('active'));
    document.getElementById('page-'+id).classList.add('active');
    document.querySelectorAll('.nav-item').forEach(n=>n.classList.remove('active'));
    if(navEl)navEl.classList.add('active');
    const t={chat:'Chat',settings:'Settings',history:'History',memory:'Long-Term Memory',iot:'IoT / LED',music:'Music & Radio',quota:'API Quota'};
    document.getElementById('pageTitle').textContent=t[id]||id;
    if(id==='history'||id==='memory'||id==='quota')load();
  }
  let currentAudio=null,audioStopped=false;
  function setSpeakBtnPlaying(playing){
    const b=document.getElementById('speakBtn');
    if(!b)return;
    b.classList.remove('btn-purple','btn-stop-audio');
    if(playing){b.textContent='⏹ Stop';b.classList.add('btn-stop-audio');}
    else{b.textContent='🔊 Play';b.classList.add('btn-purple');}
  }
  function stopAudio(){
    audioStopped=true;
    if(currentAudio){currentAudio.onended=null;currentAudio.onerror=null;currentAudio.pause();currentAudio.src='';currentAudio.load();currentAudio=null;}
    setSpeakBtnPlaying(false);
  }
  function speakText(text){
    stopAudio();audioStopped=false;
    const tok=getToken();
    const url='/api/speak?text='+encodeURIComponent(text)+(tok?'&token='+encodeURIComponent(tok):'');
    currentAudio=new Audio();currentAudio.preload='auto';
    currentAudio.oncanplay=function(){
      if(audioStopped)return;
      this.play().catch(()=>{});
      setSpeakBtnPlaying(true);
    };
    currentAudio.onended=function(){
      setSpeakBtnPlaying(false);
      currentAudio=null;
    };
    currentAudio.onerror=function(){currentAudio=null;};
    currentAudio.src=url;
  }
  function toggleSpeak(){
    if(currentAudio&&!currentAudio.paused)stopAudio();
    else if(window._lastReply)speakText(window._lastReply);
  }
  function escH(s){
    return String(s==null?'':s)
      .replace(/&/g,'&amp;')
      .replace(/</g,'&lt;')
      .replace(/>/g,'&gt;')
      .replace(/"/g,'&quot;')
      .replace(/'/g,'&#39;');
  }
  async function sendTest(){
    const inp=document.getElementById('testInput');
    const box=document.getElementById('chatBox');
    const txt=inp.value.trim();if(!txt)return;
    box.innerHTML+=`<div class="msg-row"><div class="msg-role user">You</div><div class="msg-bubble">${escH(txt)}</div></div>`;
    const tid='t'+Date.now();
    box.innerHTML+=`<div class="msg-row" id="${tid}"><div class="msg-role assistant">Jarvis</div><div class="msg-bubble typing">Thinking...</div></div>`;
    box.scrollTop=box.scrollHeight;
    document.getElementById('speakBtn').style.display='none';
    inp.value='';
    try{
      const res=await apiFetch('/api/test-chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:txt})});
      const te=document.getElementById(tid);if(te)te.remove();
      if(res.error){
        box.innerHTML+=`<div class="msg-row"><div class="msg-role assistant">Jarvis</div><div class="msg-bubble" style="color:var(--red)">Error: ${escH(res.error)}</div></div>`;
      }else{
        let iotTags='';
        if(res.iot&&res.iot.length>0){
          for(const rawItem of res.iot){
            try{
              const c=JSON.parse(rawItem);
              if(c.action==='led')iotTags+=`<span style="font-size:11px;color:var(--green);margin-left:8px">💡 Light ${escH(String(c.state).toUpperCase())}</span>`;
              else if(c.action==='volume')iotTags+=`<span style="font-size:11px;color:var(--blue);margin-left:8px">🔊 Vol ${escH(c.level)}%</span>`;
              else if(c.action==='play_http')iotTags+=`<span style="font-size:11px;color:var(--red);margin-left:8px">🎵 ${escH(c.title)}</span>`;
            }catch(e){}
          }
        }
        box.innerHTML+=`<div class="msg-row"><div class="msg-role assistant">Jarvis ${iotTags}</div><div class="msg-bubble">${escH(res.reply)}</div></div>`;
        window._lastReply=res.reply;
        document.getElementById('speakBtn').style.display='inline-flex';
        if(document.getElementById('autoSpeak').checked)speakText(res.reply);
      }
    }catch(e){
      const te=document.getElementById(tid);if(te)te.remove();
      box.innerHTML+=`<div class="msg-row"><div class="msg-role assistant">Jarvis</div><div class="msg-bubble" style="color:var(--red)">Error: ${escH(e.message)}</div></div>`;
    }
    box.scrollTop=box.scrollHeight;
    load();
  }
  async function saveSettings(){
    await apiFetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:document.getElementById('name').value,city:document.getElementById('city').value,prompt:document.getElementById('prompt').value,voice:document.getElementById('voice').value})});
    const m=document.getElementById('saveMsg');m.style.display='block';setTimeout(()=>m.style.display='none',2500);
  }
  async function addMem(){
    const inp=document.getElementById('memInput');
    const f=inp.value.trim();if(!f)return;
    inp.value='';
    await apiFetch('/api/memory',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fact:f})});
    load();
  }
  async function delMem(id){
    await apiFetch('/api/memory/'+encodeURIComponent(id),{method:'DELETE'});
    load();
  }
  async function ledCtrl(s){await apiFetch('/api/led/'+encodeURIComponent(s),{method:'POST'});}
  async function playMusic(presetQ,kind){
    const inp=document.getElementById('musicQuery');
    const q=(presetQ!==undefined?presetQ:inp.value).trim();
    if(!q)return;
    const st=document.getElementById('musicStatus');
    st.style.color='var(--dim)';st.textContent='Searching & starting HTTP stream...';
    try{
      const res=await apiFetch('/api/music/play',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:q,kind:kind||'auto'})});
      if(res.ok){st.style.color='var(--green)';st.textContent='▶ Streaming: '+res.info;}
      else{st.style.color='var(--red)';st.textContent='Error: '+(res.info||'Failed');}
    }catch(e){
      st.style.color='var(--red)';st.textContent='Error: '+e.message;
    }
    load();
  }
  async function stopMusic(){
    await apiFetch('/api/music/stop',{method:'POST'});
    const st=document.getElementById('musicStatus');
    if(st){st.style.color='var(--dim)';st.textContent='Stopped.';}
    load();
  }
  async function setVolume(v){
    v=Math.max(0,Math.min(100,parseInt(v)||0));
    document.getElementById('volSlider').value=v;
    document.getElementById('volVal').textContent=v+'%';
    await apiFetch('/api/volume/'+v,{method:'POST'});
  }
  async function clearMem(){await apiFetch('/api/clear',{method:'POST'});load();}
  async function load(){
    let r;
    try{
      r=await apiFetch('/api/state');
    }catch(e){
      return;
    }
    const conn=r.connected;
    const b=document.getElementById('espBadge');
    b.textContent=conn?'ESP32 Online':'ESP32 Offline';b.className='badge '+(conn?'online':'offline');
    const isMongo=(r.db_backend==='mongodb');
    const dbB=document.getElementById('dbBadge');
    if(dbB){dbB.textContent=isMongo?'MongoDB Atlas':'Local SQLite';dbB.className='badge '+(isMongo?'online':'offline');}
    const dbN=document.getElementById('dbNote');
    if(dbN){dbN.textContent=isMongo?'Permanently synced with MongoDB Atlas (last 50 messages shown)':'Using local SQLite (set MONGODB_URI on Render for persistent storage)';}
    document.getElementById('espDot').style.color=conn?'var(--green)':'var(--red)';
    const es=document.getElementById('esp32Status');
    if(es){es.textContent=conn?'🟢 Connected':'🔴 Disconnected';es.style.color=conn?'var(--green)':'var(--red)';}
    if(!window.loadedOnce){
      document.getElementById('name').value=r.settings.name||'Jarvis';
      if(document.getElementById('city'))document.getElementById('city').value=r.settings.city||'Indore';
      document.getElementById('prompt').value=r.settings.prompt||'';
      document.getElementById('voice').value=r.settings.voice||'hi-IN-SwaraNeural';
      window.loadedOnce=true;
    }
    if(r.settings&&r.settings.volume!==undefined){
      const v=parseInt(r.settings.volume);
      const sl=document.getElementById('volSlider');
      if(!isNaN(v)&&sl&&document.activeElement!==sl&&!window._draggingVol){
        sl.value=v;
        document.getElementById('volVal').textContent=v+'%';
      }
    }
    const ml=document.getElementById('memoryList');
    if(ml){
      if(r.memories&&r.memories.length>0){
        ml.innerHTML=r.memories.map(m=>`<div class="iot-row" style="padding:10px 14px;margin-bottom:8px"><div><div style="font-size:13px">${escH(m.fact)}</div><div style="font-size:10px;color:var(--dim);margin-top:2px">${escH(m.created_at||'')}</div></div><button class="btn btn-red btn-sm" onclick="delMem(${Number(m.id)||0})">🗑</button></div>`).join('');
      }else{ml.innerHTML='<div style="color:var(--dim);font-size:13px">No long-term memories saved yet.</div>';}
    }
    const hl=document.getElementById('historyList');
    if(hl){
      if(r.history&&r.history.length>0){
        hl.innerHTML=r.history.map(m=>{
          const roleCls=m.role==='user'?'user':'assistant';
          return `<div class="hist-item"><div class="hist-role ${roleCls}">${escH(String(m.role||'').toUpperCase())} <span class="hist-time">${escH(m.timestamp||'')}</span></div><div>${escH(m.content)}</div></div>`;
        }).join('');
      }else{hl.innerHTML='<div style="color:var(--dim);font-size:13px">No history yet.</div>';}
    }
    const ms=r.music||{};
    const mt=document.getElementById('musicTitle'),mso=document.getElementById('musicSource');
    if(mt&&mso){
      if(ms.playing){mt.textContent='🎵 '+(ms.title||'Playing');mt.style.color='var(--green)';mso.textContent='HTTP Stream via '+(ms.source||'');}
      else{mt.textContent='Nothing playing';mt.style.color='var(--text)';mso.textContent='Idle';}
    }
    const rl=r.rate_limit||{};
    if(rl.req_remaining!=null){
      const rr=parseInt(rl.req_remaining)||0,rl2=parseInt(rl.req_limit)||1;
      const tr=parseInt(rl.tok_remaining)||0,tl=parseInt(rl.tok_limit)||1;
      const rP=Math.round(rr/rl2*100),tP=Math.round(tr/tl*100);
      const rC=rP>50?'var(--green)':rP>20?'var(--yellow)':'var(--red)';
      const tC=tP>50?'var(--blue)':tP>20?'var(--yellow)':'var(--red)';
      document.getElementById('reqRem').textContent=rr.toLocaleString();document.getElementById('reqRem').style.color=rC;
      document.getElementById('reqLim').textContent=`of ${rl2.toLocaleString()} | Reset: ${rl.req_reset||'—'}`;
      document.getElementById('reqBar').style.cssText=`width:${rP}%;background:${rC}`;
      document.getElementById('tokRem').textContent=tr.toLocaleString();document.getElementById('tokRem').style.color=tC;
      document.getElementById('tokLim').textContent=`of ${tl.toLocaleString()} | Reset: ${rl.tok_reset||'—'}`;
      document.getElementById('tokBar').style.cssText=`width:${tP}%;background:${tC}`;
      document.getElementById('quotaNote').textContent='';
      const mn=document.getElementById('modelName');if(mn)mn.textContent=rl.model||'—';
    }
  }
  load();setInterval(load,4000);
</script>
</body>
</html>"""
