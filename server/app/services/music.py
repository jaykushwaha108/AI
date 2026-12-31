from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from typing import AsyncIterator, Optional, Tuple
import urllib.parse

import aiohttp

from ..config import API_TOKEN, FFMPEG_PATH, MUSIC_HTTP_TIMEOUT_SEC, YTDLP_TIMEOUT_SEC
from ..logging_cfg import get_logger
from ..utils.async_compat import run_in_thread
from ..utils.security import is_safe_public_url

logger = get_logger(__name__)

RADIO_PRESETS = {
    "lofi": ("Lo-Fi Beats (SomaFM)", "https://ice1.somafm.com/groovesalad-128-mp3", "Preset"),
    "ambient": ("Ambient Drone (SomaFM)", "https://ice1.somafm.com/dronezone-128-mp3", "Preset"),
    "rain": ("Deep Space / Rain Mood", "https://ice1.somafm.com/deepspaceone-128-mp3", "Preset"),
    "chill": ("Indie Pop / Chill", "https://ice1.somafm.com/indiepop-128-mp3", "Preset"),
}


def _yt_dlp_query(target: str, timeout_sec: int = YTDLP_TIMEOUT_SEC) -> Tuple[Optional[str], Optional[str]]:
    base_args = [
        "--no-warnings",
        "--no-playlist",
        "-f", "bestaudio[ext=m4a]/bestaudio",
        "--get-title",
        "--get-url",
        target,
    ]
    cmds = [
        [sys.executable, "-m", "yt_dlp", *base_args],
        ["yt-dlp", *base_args],
    ]
    last_err = ""
    for cmd in cmds:
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_sec,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                last_err = (proc.stderr or "").strip()[:300]
                if "No module named yt_dlp" in last_err:
                    continue
                logger.warning("yt-dlp failed (%d) for %r: %s", proc.returncode, target, last_err)
                return (None, None)
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
            url = next((ln for ln in reversed(lines) if ln.startswith(("http://", "https://"))), None)
            if not url:
                return (None, None)
            title = lines[0] if lines and lines[0] != url else None
            return (title, url)
        except FileNotFoundError:
            last_err = f"Executable not found: {cmd[0]}"
            continue
        except subprocess.TimeoutExpired:
            logger.warning("yt-dlp timed out after %ds for %r", timeout_sec, target)
            return (None, None)
    if last_err:
        logger.warning("yt-dlp unavailable: %s", last_err)
    return (None, None)


async def resolve_audio_stream(query: str, kind: str = "auto") -> Tuple[Optional[str], str, str]:
    q_raw = query.strip()
    q_low = q_raw.lower()

    if q_raw.startswith(("http://", "https://")):
        if "jiosaavn.com/" in q_low:
            m = re.search(r"jiosaavn\.com/(?:song|album)/([^/?#]+)", q_low)
            q_raw = m.group(1).replace("-", " ") if m else q_raw
            q_low = q_raw.lower()
        elif any(d in q_low for d in ("youtube.com/", "youtu.be/", "soundcloud.com/", "music.youtube.com/")):
            try:
                yt_title, yt_url = await run_in_thread(_yt_dlp_query, q_raw, 15)
                if yt_url and await run_in_thread(is_safe_public_url, yt_url):
                    return (yt_title or "Audio Stream", yt_url, "yt-dlp")
            except Exception as e:
                logger.warning("URL yt-dlp error: %s", e)
            return (None, "Could not play this link. Try entering the song name instead.", "")
        else:
            if not await run_in_thread(is_safe_public_url, q_raw):
                return (None, "Blocked unsafe or private network URL.", "")
            return (q_raw[:40], q_raw, "Direct URL")

    for key, val in RADIO_PRESETS.items():
        if key in q_low and (kind == "radio" or len(q_low.split()) <= 3):
            return val

    timeout = aiohttp.ClientTimeout(total=MUSIC_HTTP_TIMEOUT_SEC)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if kind == "radio" or any(w in q_low for w in ("radio", "fm", "station", "mirchi", "vividh")):
            clean_q = re.sub(r"\b(radio|fm|station|live|play|bajao|chalao|sunao)\b", "", q_low).strip()
            params = {
                "name": clean_q or "hindi",
                "order": "votes",
                "reverse": "true",
                "limit": "5",
                "hidebroken": "true",
            }
            if "hindi" in q_low or "bollywood" in q_low:
                params = {
                    "language": "hindi",
                    "order": "votes",
                    "reverse": "true",
                    "limit": "5",
                    "hidebroken": "true",
                }
            try:
                url = "https://de1.api.radio-browser.info/json/stations/search?" + urllib.parse.urlencode(params)
                async with session.get(url, headers={"User-Agent": "JarvisESP32/2.0"}) as r:
                    if r.status == 200:
                        stations = await r.json()
                        for st in stations:
                            s_url = st.get("url_resolved") or st.get("url")
                            if s_url and await run_in_thread(is_safe_public_url, s_url):
                                return (st.get("name", "Live Radio").strip(), s_url, "RadioBrowser")
            except Exception as e:
                logger.warning("RadioBrowser error: %s", e)

        try:
            yt_title, yt_url = await run_in_thread(_yt_dlp_query, f"ytsearch1:{q_raw}", YTDLP_TIMEOUT_SEC)
            if yt_url and await run_in_thread(is_safe_public_url, yt_url):
                return (yt_title or q_raw, yt_url, "YouTube")
        except Exception as e:
            logger.warning("yt-dlp search error: %s", e)

        try:
            url = (
                "https://discoveryprovider.audius.co/v1/tracks/search"
                f"?query={urllib.parse.quote(q_raw)}&limit=2"
            )
            async with session.get(url, headers={"User-Agent": "JarvisESP32/2.0"}) as r:
                if r.status == 200:
                    data = await r.json()
                    tracks = data.get("data") or []
                    if tracks:
                        tid = tracks[0].get("id")
                        title = tracks[0].get("title", q_raw)
                        stream_u = f"https://discoveryprovider.audius.co/v1/tracks/{tid}/stream" if tid else ""
                        if tid and await run_in_thread(is_safe_public_url, stream_u):
                            return (title, stream_u, "Audius")
        except Exception as e:
            logger.warning("Audius search error: %s", e)

    return (None, "No audio stream found from any source.", "")


async def _drain_stderr(stream: asyncio.StreamReader | None, sid: int) -> None:
    if stream is None:
        return
    try:
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                logger.warning("[Music sid=%d ffmpeg] %s", sid, text[:300])
    except Exception:
        pass


class MusicManager:
    def __init__(self) -> None:
        self._state: dict = {
            "playing": False,
            "title": "",
            "source": "",
            "url": "",
            "session_id": 0,
        }

    def public_state(self) -> dict:
        return {
            "playing": bool(self._state.get("playing", False)),
            "title": self._state.get("title", ""),
            "source": self._state.get("source", ""),
        }

    def get_stream_info(self, sid: int) -> Optional[Tuple[int, str]]:
        stream_url = self._state.get("url", "")
        active_sid = int(self._state.get("session_id", 0))
        if not stream_url or (sid and sid != active_sid):
            return None
        return (active_sid, stream_url)

    def stop(self) -> None:
        sid = int(self._state.get("session_id", 0)) + 1
        self._state = {"playing": False, "title": "", "source": "", "url": "", "session_id": sid}

    async def trigger_http_music(self, ws_sender, query: str, kind: str = "auto") -> Tuple[bool, str]:
        if not query:
            return (False, "Please enter a song or radio name.")
        title, stream_url, source = await resolve_audio_stream(query, kind)
        if not title or not stream_url:
            return (False, stream_url or "Stream not found")
        if ws_sender is None:
            return (False, f"Found '{title}' ({source}), but ESP32 is offline.")

        sid = int(self._state.get("session_id", 0)) + 1
        self._state = {
            "playing": True,
            "title": title,
            "source": source,
            "url": stream_url,
            "session_id": sid,
        }
        path = f"/api/music/stream?sid={sid}"
        if API_TOKEN:
            path += f"&token={urllib.parse.quote(API_TOKEN)}"
        sent = await ws_sender(
            {
                "type": "iot",
                "action": "play_http",
                "title": title[:34],
                "path": path,
            }
        )
        if not sent:
            self.stop()
            return (False, f"Found '{title}' ({source}), but ESP32 connection dropped.")
        logger.info("Triggered HTTP music stream sid=%d: %r (%s)", sid, title, source)
        return (True, f"{title} ({source})")

    async def stream_pcm(self, active_sid: int, stream_url: str) -> AsyncIterator[bytes]:
        """Deadlock-free ffmpeg PCM streaming (stderr is drained concurrently)."""
        proc = await asyncio.create_subprocess_exec(
            FFMPEG_PATH,
            "-loglevel", "warning",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-user_agent", "Mozilla/5.0 JarvisESP32/2.0",
            "-i", stream_url,
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            "-ar", "16000",
            "-ac", "1",
            "pipe:1",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr_task = asyncio.create_task(_drain_stderr(proc.stderr, active_sid))
        try:
            while int(self._state.get("session_id", 0)) == active_sid:
                if proc.stdout is None:
                    break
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
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            if int(self._state.get("session_id", 0)) == active_sid:
                self._state["playing"] = False


music_manager = MusicManager()
