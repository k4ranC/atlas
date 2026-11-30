"""Weather via Open-Meteo (free, no key)."""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
import httpx

from ..config import CONFIG

WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle",
       55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow",
       73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers", 81: "rain showers", 82: "violent rain showers",
       85: "snow showers", 86: "snow showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def forecast(hours_ahead: int = 12) -> dict:
    loc = CONFIG["location"]
    # Follow wherever the phone last said he is, so travel gives the right forecast automatically.
    try:
        from ..places import location_for_weather
        lat, lon, city = location_for_weather()
    except Exception:
        lat, lon, city = loc["latitude"], loc["longitude"], loc.get("city", "home")
    params = {
        "latitude": lat, "longitude": lon, "timezone": "auto",
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "hourly": "precipitation_probability,precipitation,weather_code,temperature_2m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code,sunrise,sunset",
        "forecast_days": 2,
    }
    r = httpx.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=15)
    r.raise_for_status()
    d = r.json()
    cur = d["current"]
    now = datetime.now(ZoneInfo(d.get("timezone") or "UTC")).replace(tzinfo=None)   # hourly times are local to the forecast spot
    hourly = d["hourly"]
    idx = [i for i, ts in enumerate(hourly["time"]) if datetime.fromisoformat(ts) >= now.replace(minute=0, second=0, microsecond=0)]
    window = idx[:hours_ahead]
    probs = [hourly["precipitation_probability"][i] or 0 for i in window]
    codes = [hourly["weather_code"][i] for i in window]
    max_prob = max(probs) if probs else 0
    rain_hours = [hourly["time"][i][11:16] for i in window if (hourly["precipitation_probability"][i] or 0) >= 50]
    umbrella = max_prob >= 50 or any(c >= 61 for c in codes)
    daily = d["daily"]
    return {
        "city": city,
        "now": {"temp_c": cur["temperature_2m"], "feels_like_c": cur["apparent_temperature"], "humidity": cur["relative_humidity_2m"],
                "conditions": WMO.get(cur["weather_code"], "unknown"), "wind_kmh": cur["wind_speed_10m"]},
        "today": {"high_c": daily["temperature_2m_max"][0], "low_c": daily["temperature_2m_min"][0],
                  "rain_chance_max": daily["precipitation_probability_max"][0], "conditions": WMO.get(daily["weather_code"][0], "unknown"),
                  "sunset": daily["sunset"][0][11:16]},
        "next_hours": {"max_rain_chance": max_prob, "likely_rain_at": rain_hours[:6]},
        "umbrella_recommended": umbrella,
        "summary": _summary(cur, max_prob, rain_hours, daily, city),
    }


def _summary(cur, max_prob, rain_hours, daily, city) -> str:
    s = f"{city}: {cur['temperature_2m']:.0f}°C and {WMO.get(cur['weather_code'], 'unknown')}, feels like {cur['apparent_temperature']:.0f}. "
    s += f"High {daily['temperature_2m_max'][0]:.0f}, low {daily['temperature_2m_min'][0]:.0f}. "
    if rain_hours:
        s += f"Rain likely around {rain_hours[0]}" + (f" to {rain_hours[-1]}" if len(rain_hours) > 1 else "") + f" ({max_prob}% chance). Take an umbrella."
    elif max_prob >= 30:
        s += f"Small chance of rain ({max_prob}%)."
    else:
        s += "No rain expected."
    return s
