from __future__ import annotations

import asyncio
import urllib.parse

import aiohttp

from ..config import WEATHER_TIMEOUT_SEC
from ..db import get_settings
from ..logging_cfg import get_logger
from ..utils.async_compat import run_in_thread

logger = get_logger(__name__)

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
        s = await run_in_thread(get_settings)
        city = s.get("city", "Indore")
    else:
        city = city.strip()

    timeout = aiohttp.ClientTimeout(total=WEATHER_TIMEOUT_SEC)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            geo_url = (
                "https://geocoding-api.open-meteo.com/v1/search"
                f"?name={urllib.parse.quote(city)}&count=1&language=en&format=json"
            )
            async with session.get(geo_url) as r:
                r.raise_for_status()
                geo = await r.json()
            results = geo.get("results") or []
            if not results:
                return f"Maaf kijiye, {city} ka weather data nahi mil paya."

            loc = results[0]
            lat, lon = loc["latitude"], loc["longitude"]
            loc_name = loc.get("name", city)

            w_url = (
                f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
                "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=auto&forecast_days=1"
            )
            async with session.get(w_url) as r:
                r.raise_for_status()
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
        logger.warning("Weather fetch failed for %r: %s", city, e)
        return "Abhi live weather fetch karne mein dikkat aa rahi hai."
