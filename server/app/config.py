from __future__ import annotations

from datetime import timedelta, timezone
import os
from pathlib import Path

from dotenv import load_dotenv
import imageio_ffmpeg

# Load server/.env first, then fallback to repo root .env without overriding already-set env vars
SERVER_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = SERVER_DIR.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

load_dotenv(SERVER_DIR / ".env")
load_dotenv(ROOT_DIR / ".env")

FFMPEG_PATH: str = imageio_ffmpeg.get_ffmpeg_exe()
DB_PATH: str = str(SERVER_DIR / "assistant.db")

MONGODB_URI: str = os.getenv("MONGODB_URI", "").strip()
MONGODB_DB: str = os.getenv("MONGODB_DB", "jarvis_db").strip() or "jarvis_db"
API_TOKEN: str = os.getenv("API_TOKEN", "").strip()
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()

MAX_AUDIO_BUFFER_BYTES: int = 640 * 1024  # ~20s of 16kHz 16-bit mono PCM
MIN_AUDIO_BUFFER_BYTES: int = 4000
IST_TZ = timezone(timedelta(hours=5, minutes=30))

# Audio streaming constants (16 kHz, 16-bit signed mono PCM)
AUDIO_SAMPLE_RATE: int = 16000
AUDIO_BYTES_PER_SEC: int = AUDIO_SAMPLE_RATE * 2  # 32,000 bytes/sec
AUDIO_CHUNK_SIZE: int = 4096
# Initial burst > ESP32 PREBUFFER_BYTES (20,480) so speech begins immediately
AUDIO_BURST_BYTES: int = 24576
# Slightly faster than 1.0x real-time so ESP32 ring buffer stays comfortably ahead without overflowing
AUDIO_PACING_FACTOR: float = 1.15

# Models & voices
DEFAULT_MODEL: str = "openai/gpt-oss-120b"
STT_MODEL: str = "whisper-large-v3-turbo"
WHISPER_PROMPT: str = os.getenv(
    "WHISPER_PROMPT",
    "Hindi, Hinglish, and English voice commands for Jarvis smart assistant: light on/off, volume, song, weather, memory.",
).strip()

ALLOWED_VOICES = {
    "hi-IN-SwaraNeural",
    "hi-IN-MadhurNeural",
    "en-IN-NeerjaNeural",
    "en-IN-PrabhatNeural",
}

FEMALE_VOICES = {"hi-IN-SwaraNeural", "en-IN-NeerjaNeural"}

# Timeouts (seconds)
LLM_TIMEOUT_SEC: float = float(os.getenv("LLM_TIMEOUT_SEC", "25"))
LLM_MAX_RETRIES: int = int(os.getenv("LLM_MAX_RETRIES", "2"))
TTS_TIMEOUT_SEC: float = float(os.getenv("TTS_TIMEOUT_SEC", "30"))
WEATHER_TIMEOUT_SEC: float = float(os.getenv("WEATHER_TIMEOUT_SEC", "8"))
MUSIC_HTTP_TIMEOUT_SEC: float = float(os.getenv("MUSIC_HTTP_TIMEOUT_SEC", "10"))
YTDLP_TIMEOUT_SEC: int = int(os.getenv("YTDLP_TIMEOUT_SEC", "12"))

DEFAULT_SETTINGS = {
    "name": "Jarvis",
    "prompt": (
        "Tum ek ultra-smart, friendly aur natural human-like AI companion ho, "
        "bilkul ChatGPT aur Gemini ki tarah. Baat karne ka andaaz natural, casual "
        "aur empathetic hona chahiye (Hindi/Hinglish). Current facts: Current year 2026 hai. "
        "India me 28 states aur 8 UTs hain. Madhya Pradesh ke Chief Minister Dr. Mohan Yadav hain. "
        "PM Narendra Modi hain. Agar user tumhe correct kare ya bole galat answer hai to bina "
        "behes kiye vinamrata se samjho aur update do. Response short, clear aur natural 1-3 sentences me do."
    ),
    "voice": "hi-IN-SwaraNeural",
    "model": DEFAULT_MODEL,
    "volume": "80",
    "city": "Indore",
}

ALLOWED_SETTING_KEYS = frozenset(DEFAULT_SETTINGS.keys())
