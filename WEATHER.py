#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Smart Weather System for India - v2
===================================
Improved accuracy, correctness and reliability over v1.

Key upgrades
------------
  * Simple default output (temperature, humidity, visibility, cloud/condition,
    wind, rain probability + timing, fog, 7-day forecast, AQI, short tip);
    use --verbose for model/source details
  * Location: India Post PIN lookup + Nominatim / OpenWeather / Open-Meteo fallbacks
  * 6 data sources: Open-Meteo (ECMWF+GFS+ICON ensemble), MET Norway, OpenWeather,
    WeatherAPI, Tomorrow.io, Open-Meteo Air Quality + CPCB/WAQI - every source is
    optional; if one fails or a key breaks, the rest still produce a full report
  * Rain probability from real precipitation-probability fields, rain timing,
    fog risk (visibility + fog codes/symbols), CPCB AQI bands, daily confidence
  * Correct units everywhere, timeouts, retries, local file cache
  * CLI batch mode + JSON export; optional --map radar overlay

Usage
-----
    python WEATHER.py 721515 721507
    python WEATHER.py 721515 --verbose
    python WEATHER.py 721515 --json report.json
    python WEATHER.py                      # interactive mode
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

try:
    import folium
except Exception:  # folium optional, only needed for --map
    folium = None

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

__version__ = "2.0"

APP_NAME = "SmartWeatherSystem/2.0 (personal weather dashboard)"
TIMEOUT = int(os.getenv("WEATHER_TIMEOUT", "15"))
CACHE_TTL_DEFAULT = 600
CACHE_DIR = Path(os.getenv("WEATHER_CACHE_DIR", Path.home() / ".cache" / "smart_weather"))
CACHE_ENABLED = True

# Keys can be overridden with environment variables. The defaults are the
# original keys from v1 - rotate them if this file is ever shared publicly.
API_KEYS = {
    "openweather": os.getenv("OPENWEATHER_API_KEY", "8517cbc68c390f318c9cecf37c25f843"),
    "weatherapi": os.getenv("WEATHERAPI_KEY", "325a483e9133492caba111328260304"),
    "aqicn": os.getenv("AQICN_TOKEN", "43b43c65afd95e15fe8d1f8aa0403466117ab61e"),
    "tomorrowio": os.getenv("TOMORROWIO_API_KEY", "wc6J6KoqtgerkwHGHQGkQ4rbd8oa5dsv"),
}

MODELS = ["ecmwf_ifs025", "gfs_seamless", "icon_seamless"]

WMO = {
    0: ("Clear sky", "☀️"),
    1: ("Mainly clear", "🌤️"),
    2: ("Partly cloudy", "⛅"),
    3: ("Overcast", "☁️"),
    45: ("Fog", "🌫️"),
    48: ("Rime fog", "🌫️"),
    51: ("Light drizzle", "🌦️"),
    53: ("Drizzle", "🌦️"),
    55: ("Dense drizzle", "🌧️"),
    56: ("Freezing drizzle", "🌧️"),
    57: ("Freezing drizzle", "🌧️"),
    61: ("Light rain", "🌦️"),
    63: ("Rain", "🌧️"),
    65: ("Heavy rain", "🌧️"),
    66: ("Freezing rain", "🌧️"),
    67: ("Freezing rain", "🌧️"),
    71: ("Light snow", "🌨️"),
    73: ("Snow", "🌨️"),
    75: ("Heavy snow", "❄️"),
    77: ("Snow grains", "🌨️"),
    80: ("Light showers", "🌦️"),
    81: ("Showers", "🌧️"),
    82: ("Violent showers", "⛈️"),
    85: ("Snow showers", "🌨️"),
    86: ("Heavy snow showers", "❄️"),
    95: ("Thunderstorm", "⛈️"),
    96: ("Thunderstorm + hail", "⛈️"),
    99: ("Severe thunderstorm", "⛈️"),
}

STATE_ALIASES = {
    "west bengal": ["west bengal", "paschim banga"],
    "odisha": ["odisha", "orissa"],
    "uttarakhand": ["uttarakhand", "uttaranchal"],
    "puducherry": ["puducherry", "pondicherry"],
}

AQI_ADVICE = {
    "Good": "Air quality is good - enjoy outdoor activities.",
    "Satisfactory": "Air quality is acceptable; very sensitive people should limit long outdoor exertion.",
    "Moderate": "Sensitive groups (kids, elderly, asthma) should reduce prolonged outdoor activity.",
    "Poor": "Avoid outdoor exercise; wear a mask if you must go out.",
    "Very Poor": "Stay indoors where possible; use an N95 mask outdoors.",
    "Severe": "Health emergency - avoid outdoor activity, keep windows closed, use an air purifier if available.",
}


class WeatherError(RuntimeError):
    pass


class LocationError(RuntimeError):
    pass


class FetchError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def to_float(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _at(seq, index):
    if not seq or index < 0 or index >= len(seq):
        return None
    return to_float(seq[index])


def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def blend(pairs):
    """Weighted mean ignoring None values; weights are renormalised."""
    clean = [(float(v), float(w)) for v, w in pairs if v is not None and w > 0]
    if not clean:
        return None
    total = sum(w for _, w in clean)
    return sum(v * w for v, w in clean) / total


def _mul(value, factor):
    return None if value is None else value * factor


def _div(value, factor):
    if value is None or not factor:
        return None
    return value / factor


def fmt(value, digits=1):
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}"
    return str(value)


def compass(deg):
    if deg is None:
        return ""
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[int((float(deg) % 360) / 22.5 + 0.5) % 16]


def norm(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " ".join(text.replace("-", " ").split())


def _parse_dt(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def dew_point(temp, rh):
    if temp is None or rh is None or rh <= 0:
        return None
    a, b = 17.62, 243.12
    gamma = math.log(rh / 100.0) + (a * temp) / (b + temp)
    return (b * gamma) / (a - gamma)


def slug(text):
    keep = [c if c.isalnum() else "_" for c in text]
    return "".join(keep).strip("_")[:40] or "location"


# ---------------------------------------------------------------------------
# HTTP with cache / retry / timeout
# ---------------------------------------------------------------------------

def http_json(url, params=None, ttl=CACHE_TTL_DEFAULT, retries=2):
    global CACHE_ENABLED
    cache_file = None
    if CACHE_ENABLED:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(
                (url + "|" + json.dumps(params or {}, sort_keys=True)).encode("utf-8")
            ).hexdigest()[:20]
            cache_file = CACHE_DIR / f"{digest}.json"
            if ttl > 0 and cache_file.exists() and (time.time() - cache_file.stat().st_mtime) < ttl:
                try:
                    return json.loads(cache_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        except OSError:
            cache_file = None

    last_error = "unknown error"
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=TIMEOUT,
                                headers={"User-Agent": APP_NAME})
            if resp.status_code == 200:
                data = resp.json()
                if CACHE_ENABLED and cache_file is not None and ttl > 0:
                    try:
                        cache_file.write_text(json.dumps(data), encoding="utf-8")
                    except OSError:
                        pass
                return data
            last_error = f"HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403, 404):
                break
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(0.7 * (attempt + 1))
    raise FetchError(f"{last_error} ({url.split('?')[0]})")


# ---------------------------------------------------------------------------
# Location resolution
# ---------------------------------------------------------------------------

_LAST_NOMINATIM = 0.0


def nominatim_search(query, limit=5):
    global _LAST_NOMINATIM
    wait = 1.1 - (time.time() - _LAST_NOMINATIM)
    if wait > 0:
        time.sleep(wait)
    _LAST_NOMINATIM = time.time()
    return http_json(
        "https://nominatim.openstreetmap.org/search",
        params={
            "q": query,
            "format": "jsonv2",
            "limit": limit,
            "countrycodes": "in",
            "addressdetails": 1,
            "accept-language": "en",
        },
        ttl=7 * 86400,
    )


def india_post_lookup(pincode):
    data = http_json(f"https://api.postalpincode.in/pincode/{pincode}", ttl=30 * 86400)
    if not isinstance(data, list) or not data:
        return None
    record = data[0]
    if record.get("Status") != "Success":
        return None
    offices = record.get("PostOffice") or []
    if not offices:
        return None
    delivery = [o for o in offices if o.get("DeliveryStatus") == "Delivery"]
    main = delivery[0] if delivery else offices[0]
    blocks = []
    for office in offices:
        block = (office.get("Block") or "").strip()
        if block and block not in blocks:
            blocks.append(block)
    return {
        "pincode": pincode,
        "place": (main.get("Name") or "").strip(),
        "block": (main.get("Block") or "").strip(),
        "district": (main.get("District") or "").strip(),
        "state": (main.get("State") or "").strip(),
        "blocks": blocks,
        "offices": len(offices),
    }


def state_matches(hit, state):
    if not state:
        return True
    hay = norm(hit.get("display_name", "")) + " " + norm(json.dumps(hit.get("address", {})))
    needle = norm(state)
    if needle in hay:
        return True
    return any(alias in hay for alias in STATE_ALIASES.get(needle, []))


def _make_location(query, hit, postal, precision):
    address = hit.get("address") or {}
    display = hit.get("display_name") or hit.get("name") or query
    if postal:
        place = postal["place"]
        block = postal["block"]
        district = postal["district"] or address.get("state_district") or address.get("county") or ""
        state = postal["state"] or address.get("state") or ""
    else:
        place = hit.get("name") or display.split(",")[0].strip()
        block = address.get("suburb") or address.get("town") or ""
        district = (address.get("state_district") or address.get("county")
                    or address.get("city") or "")
        state = address.get("state") or ""
    return {
        "query": query,
        "place": place,
        "block": block,
        "district": district,
        "state": state,
        "lat": float(hit["lat"]),
        "lon": float(hit["lon"]),
        "display_name": display,
        "precision": precision,
        "pincode": postal["pincode"] if postal else None,
        "postal": postal,
    }


def _openmeteo_geocode(name):
    data = http_json(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": name, "count": 5, "language": "en", "format": "json", "countryCode": "IN"},
        ttl=30 * 86400,
    )
    return data.get("results") or []


def resolve_location(query):
    query = str(query).strip()
    if not query:
        raise LocationError("Empty location.")
    errors = []

    if query.isdigit() and len(query) == 6:
        postal = None
        postal_checked = False
        try:
            postal = india_post_lookup(query)
            postal_checked = True
        except FetchError as exc:
            errors.append(f"India Post: {exc}")

        if postal_checked and postal is None:
            raise LocationError(
                f"PIN code {query} India Post database mein nahi mila - sahi 6-digit PIN daalein."
            )

        queries = [(f"{query}, India", "pincode area")]
        if postal:
            if postal["block"] and postal["district"]:
                queries.append(
                    (f'{postal["block"]}, {postal["district"]}, {postal["state"]}, India', "block centroid")
                )
            if postal["district"]:
                queries.append(
                    (f'{postal["district"]}, {postal["state"]}, India', "district centroid")
                )

        for text, precision in queries:
            try:
                hits = nominatim_search(text)
            except FetchError as exc:
                errors.append(f"OSM: {exc}")
                hits = []
            for hit in hits:
                if postal:
                    if not state_matches(hit, postal["state"]):
                        continue
                else:
                    addr = hit.get("address") or {}
                    if str(addr.get("postcode", "")) != query and query not in str(hit.get("display_name", "")):
                        continue
                return _make_location(query, hit, postal, precision)

        # Fallback 1: OpenWeather zip geocoding
        try:
            data = http_json(
                "https://api.openweathermap.org/geo/1.0/zip",
                params={"zip": f"{query},IN", "appid": API_KEYS["openweather"]},
                ttl=30 * 86400,
            )
            if data.get("lat") is not None:
                return _make_location(
                    query,
                    {"lat": data["lat"], "lon": data["lon"],
                     "display_name": data.get("name", ""), "name": data.get("name", "")},
                    postal, "pincode (OpenWeather zip)",
                )
        except FetchError as exc:
            errors.append(f"OWM zip: {exc}")

        # Fallback 2: geocode block / district name via Open-Meteo
        if postal:
            for name in (postal["block"], postal["district"]):
                if not name:
                    continue
                try:
                    results = _openmeteo_geocode(name)
                except FetchError:
                    continue
                for res in results:
                    if "india" not in norm(str(res.get("country", ""))):
                        continue
                    return _make_location(
                        query,
                        {"lat": res["latitude"], "lon": res["longitude"],
                         "display_name": f'{res["name"]}, {res.get("admin1", "")}',
                         "name": res["name"]},
                        postal, "block (Open-Meteo geocode)",
                    )
    else:
        for text in (f"{query}, India", query):
            try:
                hits = nominatim_search(text)
            except FetchError as exc:
                errors.append(f"OSM: {exc}")
                hits = []
            if hits:
                return _make_location(query, hits[0], None, "city")
        try:
            results = _openmeteo_geocode(query)
        except FetchError as exc:
            results = []
            errors.append(f"Open-Meteo geocode: {exc}")
        for res in results:
            if "india" not in norm(str(res.get("country", ""))):
                continue
            return _make_location(
                query,
                {"lat": res["latitude"], "lon": res["longitude"],
                 "display_name": f'{res["name"]}, {res.get("admin1", "")}',
                 "name": res["name"]},
                None, "city (Open-Meteo geocode)",
            )

    detail = "; ".join(errors) if errors else "no matching result"
    raise LocationError(f"Location not found for '{query}' ({detail})")


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def _fetch_om(lat, lon):
    return http_json(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "current": ",".join([
                "temperature_2m", "relative_humidity_2m", "apparent_temperature",
                "precipitation", "rain", "weather_code", "cloud_cover", "pressure_msl",
                "surface_pressure", "wind_speed_10m", "wind_direction_10m",
                "wind_gusts_10m", "visibility", "is_day",
            ]),
            "hourly": ",".join([
                "temperature_2m", "precipitation_probability", "precipitation",
                "weather_code", "wind_speed_10m", "relative_humidity_2m",
                "dew_point_2m", "apparent_temperature", "uv_index", "visibility",
            ]),
            "daily": ",".join([
                "weather_code", "temperature_2m_max", "temperature_2m_min",
                "apparent_temperature_max", "apparent_temperature_min",
                "sunrise", "sunset", "uv_index_max", "precipitation_sum", "rain_sum",
                "precipitation_probability_max", "precipitation_hours",
                "wind_speed_10m_max", "wind_gusts_10m_max",
            ]),
            "timezone": "auto",
            "forecast_days": 7,
            "wind_speed_unit": "kmh",
        },
        ttl=900,
    )


def _fetch_ensemble(lat, lon):
    return http_json(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "daily": ",".join([
                "temperature_2m_max", "temperature_2m_min",
                "precipitation_probability_max", "precipitation_sum",
            ]),
            "models": ",".join(MODELS),
            "timezone": "auto",
            "forecast_days": 7,
            "wind_speed_unit": "kmh",
        },
        ttl=3600,
    )


def _fetch_owm(lat, lon):
    owm_current = http_json(
        "https://api.openweathermap.org/data/2.5/weather",
        params={"lat": lat, "lon": lon, "appid": API_KEYS["openweather"], "units": "metric"},
        ttl=600,
    )
    owm_forecast = http_json(
        "https://api.openweathermap.org/data/2.5/forecast",
        params={"lat": lat, "lon": lon, "appid": API_KEYS["openweather"], "units": "metric"},
        ttl=1800,
    )
    owm = {"current": owm_current, "forecast": owm_forecast, "air": None}
    try:
        owm["air"] = http_json(
            "https://api.openweathermap.org/data/2.5/air_pollution",
            params={"lat": lat, "lon": lon, "appid": API_KEYS["openweather"]},
            ttl=1800,
        )
    except FetchError:
        owm["air"] = None
    return owm


def _fetch_weatherapi(lat, lon):
    wa = http_json(
        "https://api.weatherapi.com/v1/forecast.json",
        params={
            "key": API_KEYS["weatherapi"],
            "q": f"{lat},{lon}",
            "days": 7,
            "aqi": "yes",
            "alerts": "yes",
        },
        ttl=1800,
    )
    if isinstance(wa, dict) and wa.get("error"):
        raise FetchError(str(wa["error"].get("message", "WeatherAPI error")))
    return wa


def _fetch_metno(lat, lon):
    metno = http_json(
        "https://api.met.no/weatherapi/locationforecast/2.0/compact",
        params={"lat": lat, "lon": lon},
        ttl=900,
    )
    ts = ((metno.get("properties") or {}).get("timeseries") or [])
    if not ts:
        raise FetchError("empty forecast")
    return metno


def _fetch_tomorrow(lat, lon):
    tomorrow = http_json(
        "https://api.tomorrow.io/v4/weather/forecast",
        params={
            "location": f"{lat},{lon}",
            "timesteps": "1h",
            "apikey": API_KEYS["tomorrowio"],
        },
        ttl=900,
    )
    hourly_tl = ((tomorrow.get("timelines") or {}).get("hourly") or [])
    if not hourly_tl:
        raise FetchError("empty forecast")
    return tomorrow


def _fetch_om_air(lat, lon):
    om_air = http_json(
        "https://air-quality-api.open-meteo.com/v1/air-quality",
        params={
            "latitude": lat,
            "longitude": lon,
            "current": "pm2_5,pm10",
            "timezone": "auto",
        },
        ttl=1800,
    )
    if not om_air.get("current"):
        raise FetchError("empty response")
    return om_air


def _fetch_waqi(lat, lon):
    """Find the nearest CPCB/WAQI station.

    WAQI's /feed/geo endpoint does not always return the truly nearest station
    (it returns Durgapur for Jhargram even though Jhargram Raj College is much
    closer), so scan /map/bounds and pick the closest station with a valid AQI.
    """
    token = API_KEYS["aqicn"]
    for span in (0.5, 1.2):
        try:
            bounds = http_json(
                "https://api.waqi.info/map/bounds",
                params={
                    "latlng": f"{lat - span:.3f},{lon - span:.3f},{lat + span:.3f},{lon + span:.3f}",
                    "networks": "all",
                    "token": token,
                },
                ttl=900,
            )
        except FetchError:
            bounds = None
        if not bounds or bounds.get("status") != "ok":
            continue
        candidates = []
        for station in bounds.get("data") or []:
            aqi_val = to_float(station.get("aqi"))
            if aqi_val is None or aqi_val <= 0:
                continue
            try:
                dist = haversine_km(lat, lon, float(station["lat"]), float(station["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if station.get("uid") is None:
                continue
            candidates.append((dist, station))
        if not candidates:
            continue
        candidates.sort(key=lambda item: item[0])
        dist, station = candidates[0]
        if dist > 120:
            break
        uid = station["uid"]
        try:
            feed = http_json(
                f"https://api.waqi.info/feed/@{uid}/",
                params={"token": token},
                ttl=1200,
            )
        except FetchError:
            feed = None
        if feed and feed.get("status") == "ok" and isinstance(feed.get("data"), dict):
            aqi_val = to_float(feed["data"].get("aqi"))
            if aqi_val is not None and aqi_val > 0:
                return feed
        # Fall back to the summary returned by map/bounds
        summary = station.get("station") or {}
        return {
            "status": "ok",
            "data": {
                "aqi": to_float(station.get("aqi")),
                "dominentpol": None,
                "iaqi": {},
                "city": {
                    "name": summary.get("name"),
                    "geo": [station.get("lat"), station.get("lon")],
                },
            },
        }

    # Final fallback: WAQI geo endpoint
    waqi = http_json(
        f"https://api.waqi.info/feed/geo:{lat};{lon}/",
        params={"token": token},
        ttl=1200,
    )
    if waqi.get("status") != "ok":
        raise FetchError(str(waqi.get("data", "no station nearby")))
    return waqi


def fetch_all_sources(lat, lon):
    tasks = [
        ("open_meteo", "Open-Meteo (current/hourly/daily)", _fetch_om),
        ("ensemble", "Open-Meteo ensemble (ECMWF/GFS/ICON)", _fetch_ensemble),
        ("owm", "OpenWeather (current/forecast)", _fetch_owm),
        ("weatherapi", "WeatherAPI (current/forecast/AQI)", _fetch_weatherapi),
        ("metno", "MET Norway", _fetch_metno),
        ("tomorrowio", "Tomorrow.io", _fetch_tomorrow),
        ("om_air", "Open-Meteo Air Quality", _fetch_om_air),
        ("waqi", "WAQI (CPCB AQI)", _fetch_waqi),
    ]
    result = {}
    fetched = {}
    # Fetch all sources in parallel so the first run is fast too (~2-4s vs ~10s)
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {pool.submit(fn, lat, lon): (key, label) for key, label, fn in tasks}
        for future in as_completed(futures):
            key, label = futures[future]
            try:
                result[key] = future.result()
                fetched[label] = "ok"
            except Exception as exc:  # noqa: BLE001
                result[key] = None
                fetched[label] = str(exc)
    status = {label: fetched.get(label, "unknown error") for _, label, _ in tasks}
    return result, status


# ---------------------------------------------------------------------------
# Analysis / fusion
# ---------------------------------------------------------------------------

def _tomorrow_hourly(sources):
    return ((((sources.get("tomorrowio") or {}).get("timelines") or {}).get("hourly")) or [])


def analyze_current(sources, now_local):
    om = sources.get("open_meteo") or {}
    om_cur = om.get("current") or {}
    owm_cur = ((sources.get("owm") or {}).get("current") or {})
    wa_cur = ((sources.get("weatherapi") or {}).get("current") or {})

    met_ts = (((sources.get("metno") or {}).get("properties") or {}).get("timeseries") or [])
    met_inst = ((((met_ts[0] if met_ts else {}).get("data") or {}).get("instant") or {}).get("details") or {})

    tm_hourly = _tomorrow_hourly(sources)
    tm_vals = ((tm_hourly[0] if tm_hourly else {}).get("values") or {})

    owm_main = owm_cur.get("main") or {}
    owm_wind = owm_cur.get("wind") or {}

    om_temp = to_float(om_cur.get("temperature_2m"))
    met_temp = to_float(met_inst.get("air_temperature"))
    owm_temp = to_float(owm_main.get("temp"))
    wa_temp = to_float(wa_cur.get("temp_c"))
    tm_temp = to_float(tm_vals.get("temperature"))
    temp = blend([
        (om_temp, 0.30), (met_temp, 0.20), (owm_temp, 0.15),
        (wa_temp, 0.15), (tm_temp, 0.20),
    ])

    feels = blend([
        (to_float(om_cur.get("apparent_temperature")), 0.40),
        (to_float(owm_main.get("feels_like")), 0.20),
        (to_float(wa_cur.get("feelslike_c")), 0.20),
        (to_float(tm_vals.get("temperatureApparent")), 0.20),
    ])

    humidity = blend([
        (to_float(om_cur.get("relative_humidity_2m")), 0.30),
        (to_float(met_inst.get("relative_humidity")), 0.20),
        (to_float(owm_main.get("humidity")), 0.15),
        (to_float(wa_cur.get("humidity")), 0.15),
        (to_float(tm_vals.get("humidity")), 0.20),
    ])

    wind_kmh = blend([
        (to_float(om_cur.get("wind_speed_10m")), 0.30),
        (_mul(to_float(met_inst.get("wind_speed")), 3.6), 0.20),  # m/s -> km/h
        (_mul(to_float(owm_wind.get("speed")), 3.6), 0.15),
        (to_float(wa_cur.get("wind_kph")), 0.15),
        (_mul(to_float(tm_vals.get("windSpeed")), 3.6), 0.20),
    ])

    gust_kmh = blend([
        (to_float(om_cur.get("wind_gusts_10m")), 0.40),
        (_mul(to_float(owm_wind.get("gust")), 3.6), 0.20),
        (to_float(wa_cur.get("gust_kph")), 0.20),
        (_mul(to_float(tm_vals.get("windGust")), 3.6), 0.20),
    ])

    pressure = blend([
        (to_float(om_cur.get("pressure_msl")), 0.35),
        (to_float(met_inst.get("air_pressure_at_sea_level")), 0.25),
        (to_float(owm_main.get("pressure")), 0.15),
        (to_float(wa_cur.get("pressure_mb")), 0.15),
        (to_float(tm_vals.get("pressureSeaLevel")), 0.10),
    ])

    cloud = blend([
        (to_float(om_cur.get("cloud_cover")), 0.30),
        (to_float(met_inst.get("cloud_area_fraction")), 0.25),
        (to_float((owm_cur.get("clouds") or {}).get("all")), 0.15),
        (to_float(wa_cur.get("cloud")), 0.15),
        (to_float(tm_vals.get("cloudCover")), 0.15),
    ])

    visibility_km = blend([
        (_div(to_float(om_cur.get("visibility")), 1000.0), 0.35),
        (_div(to_float(owm_cur.get("visibility")), 1000.0), 0.15),
        (to_float(wa_cur.get("vis_km")), 0.20),
        (to_float(tm_vals.get("visibility")), 0.30),
    ])

    wind_deg = to_float(om_cur.get("wind_direction_10m"))
    if wind_deg is None:
        wind_deg = to_float(met_inst.get("wind_from_direction"))
    if wind_deg is None:
        wind_deg = to_float(owm_wind.get("deg"))
    if wind_deg is None:
        wind_deg = to_float(wa_cur.get("wind_degree"))
    if wind_deg is None:
        wind_deg = to_float(tm_vals.get("windDirection"))

    code = to_float(om_cur.get("weather_code"))
    condition = None
    if code is not None:
        condition = WMO.get(int(code), ("Unknown", "❔"))[0]
    if not condition:
        condition = (wa_cur.get("condition") or {}).get("text")
    if not condition:
        owm_weather = (owm_cur.get("weather") or [{}])[0]
        condition = (owm_weather.get("description") or "").title() or "—"

    is_day = om_cur.get("is_day")
    if is_day is None:
        is_day = wa_cur.get("is_day")

    return {
        "observed_at": om_cur.get("time") or (now_local.isoformat(timespec="minutes")),
        "temperature": temp,
        "feels_like": feels,
        "humidity": humidity,
        "dew_point": dew_point(temp, humidity),
        "wind_kmh": wind_kmh,
        "wind_deg": wind_deg,
        "wind_dir": compass(wind_deg),
        "gust_kmh": gust_kmh,
        "pressure": pressure,
        "visibility_km": visibility_km,
        "cloud": cloud,
        "condition": condition,
        "condition_code": int(code) if code is not None else None,
        "is_day": is_day,
        "source_temps": {
            "Open-Meteo": om_temp,
            "MET Norway": met_temp,
            "OpenWeather": owm_temp,
            "WeatherAPI": wa_temp,
            "Tomorrow.io": tm_temp,
        },
    }


def _weather_code_at(seq, index):
    value = _at(seq, index)
    return int(value) if value is not None else None


def _utc_epoch(text):
    dt = _parse_dt(text)
    if not dt:
        return None
    return dt.replace(tzinfo=timezone.utc).timestamp()


def analyze_rain(sources, now_local, now_epoch):
    om = sources.get("open_meteo") or {}
    hourly = om.get("hourly") or {}
    times = hourly.get("time") or []
    probs = hourly.get("precipitation_probability") or []
    precs = hourly.get("precipitation") or []
    codes = hourly.get("weather_code") or []
    temps = hourly.get("temperature_2m") or []
    h_vis = hourly.get("visibility") or []

    idx = 0
    floor = now_local.replace(minute=0, second=0, microsecond=0)
    for i, ts in enumerate(times):
        dt = _parse_dt(ts)
        if dt and dt >= floor:
            idx = i
            break
    end = min(idx + 24, len(times))
    window = range(idx, end)

    om_prob = None
    om_mm = None
    thunder = False
    if window:
        pvals = [_at(probs, i) for i in window]
        pvals = [p for p in pvals if p is not None]
        if pvals:
            om_prob = max(pvals)
        mvals = [_at(precs, i) for i in window]
        mvals = [m for m in mvals if m is not None]
        if mvals:
            om_mm = sum(mvals)
        thunder = any((_weather_code_at(codes, i) or 0) >= 95 for i in window)

    # WeatherAPI next 24h hourly
    wa_days = (((sources.get("weatherapi") or {}).get("forecast") or {}).get("forecastday") or [])
    wa_probs, wa_mm_sum, wa_next = [], 0.0, None
    wa_hourly = []
    for day in wa_days:
        for hour in day.get("hour") or []:
            ep = hour.get("time_epoch")
            if ep is None:
                continue
            if now_epoch - 1800 <= ep <= now_epoch + 24 * 3600:
                p = to_float(hour.get("chance_of_rain"))
                mm = to_float(hour.get("precip_mm"))
                if p is not None:
                    wa_probs.append(p)
                    if wa_next is None and p >= 50:
                        wa_next = (hour.get("time"), p)
                if mm is not None:
                    wa_mm_sum += mm
                wa_hourly.append({"time": hour.get("time"), "prob": p, "mm": mm,
                                  "temp": to_float(hour.get("temp_c"))})
                if (hour.get("condition") or {}).get("code") == 1087:
                    thunder = True
    wa_prob = max(wa_probs) if wa_probs else None
    wa_mm = wa_mm_sum if wa_probs else None

    # OpenWeather 3-hourly forecast next 24h (pop is 0..1)
    owm_fc = (((sources.get("owm") or {}).get("forecast") or {}).get("list") or [])
    owm_probs, owm_mm_sum = [], 0.0
    for item in owm_fc:
        dt = item.get("dt")
        if dt is None or not (now_epoch - 3600 <= dt <= now_epoch + 24 * 3600):
            continue
        pop = to_float(item.get("pop"))
        if pop is not None:
            owm_probs.append(pop * 100.0)
        owm_mm_sum += to_float((item.get("rain") or {}).get("3h")) or 0.0
        owm_mm_sum += to_float((item.get("snow") or {}).get("3h")) or 0.0
        wid = ((item.get("weather") or [{}])[0]).get("id") or 0
        if 200 <= wid < 300:
            thunder = True
    owm_prob = max(owm_probs) if owm_probs else None
    owm_mm = owm_mm_sum if owm_probs else None

    # MET Norway precipitation next 24h (mm) + thunder/fog symbols
    met_ts = (((sources.get("metno") or {}).get("properties") or {}).get("timeseries") or [])
    met_mm_sum, met_count = 0.0, 0
    for entry in met_ts:
        ep = _utc_epoch(entry.get("time"))
        if ep is None or not (now_epoch - 1800 <= ep <= now_epoch + 24 * 3600):
            continue
        data = entry.get("data") or {}
        next1 = data.get("next_1_hours") or {}
        amount = to_float((next1.get("details") or {}).get("precipitation_amount"))
        symbol = (next1.get("summary") or {}).get("symbol_code") or ""
        if "thunder" in symbol:
            thunder = True
        if amount is not None:
            met_mm_sum += amount
            met_count += 1
    met_mm = met_mm_sum if met_count else None

    # Tomorrow.io hourly forecast next 24h
    tm_probs, tm_mm_sum, tm_count = [], 0.0, 0
    for entry in _tomorrow_hourly(sources):
        ep = _utc_epoch(entry.get("time"))
        if ep is None or not (now_epoch - 1800 <= ep <= now_epoch + 24 * 3600):
            continue
        values = entry.get("values") or {}
        p = to_float(values.get("precipitationProbability"))
        acc = to_float(values.get("rainAccumulation"))
        if p is not None:
            tm_probs.append(p)
        if acc is not None:
            tm_mm_sum += acc
            tm_count += 1
        if values.get("weatherCode") == 8000:
            thunder = True
    tm_prob = max(tm_probs) if tm_probs else None
    tm_mm = tm_mm_sum if tm_count else None

    prob_pairs = []
    if om_prob is not None:
        prob_pairs.append((om_prob, 0.35))
    if wa_prob is not None:
        prob_pairs.append((wa_prob, 0.25))
    if owm_prob is not None:
        prob_pairs.append((owm_prob, 0.15))
    if tm_prob is not None:
        prob_pairs.append((tm_prob, 0.25))
    probability = blend(prob_pairs) or 0.0

    mm_pairs = []
    if om_mm is not None:
        mm_pairs.append((om_mm, 0.30))
    if wa_mm is not None:
        mm_pairs.append((wa_mm, 0.20))
    if owm_mm is not None:
        mm_pairs.append((owm_mm, 0.15))
    if met_mm is not None:
        mm_pairs.append((met_mm, 0.20))
    if tm_mm is not None:
        mm_pairs.append((tm_mm, 0.15))
    expected_mm = blend(mm_pairs) or 0.0

    # Fog risk (next 12 hours): low visibility or fog codes/symbols
    fog_high = False
    fog_possible = False
    for i in range(idx, min(idx + 12, len(times))):
        code_i = _weather_code_at(codes, i)
        vis_i = _at(h_vis, i)
        if code_i in (45, 48) or (vis_i is not None and vis_i < 1000):
            fog_high = True
        elif vis_i is not None and vis_i < 3000:
            fog_possible = True
    for entry in met_ts:
        ep = _utc_epoch(entry.get("time"))
        if ep is None or not (now_epoch - 1800 <= ep <= now_epoch + 12 * 3600):
            continue
        next1 = (entry.get("data") or {}).get("next_1_hours") or {}
        symbol = (next1.get("summary") or {}).get("symbol_code") or ""
        if "fog" in symbol:
            fog_high = True
    for entry in _tomorrow_hourly(sources):
        ep = _utc_epoch(entry.get("time"))
        if ep is None or not (now_epoch - 1800 <= ep <= now_epoch + 12 * 3600):
            continue
        values = entry.get("values") or {}
        tm_code = values.get("weatherCode")
        tm_vis = to_float(values.get("visibility"))
        if tm_code == 2000 or (tm_code == 2100 and tm_vis is not None and tm_vis < 2.0):
            fog_high = True
        elif tm_code == 2100:
            fog_possible = True
    if fog_high:
        fog_risk, fog_note = "High", "Fog likely in the next 12 hours - drive carefully."
    elif fog_possible:
        fog_risk, fog_note = "Possible", "Light fog or mist possible - visibility may drop."
    else:
        fog_risk, fog_note = "None", "No fog expected."

    vals = [p for p, _ in prob_pairs]
    if len(vals) >= 2:
        spread = max(vals) - min(vals)
        confidence = "High" if spread <= 20 else "Medium" if spread <= 40 else "Low"
    else:
        confidence = "Medium"

    # Next rain timing
    next_rain_time = None
    next_rain_prob = None
    for i in window:
        p = _at(probs, i) or 0.0
        mm = _at(precs, i) or 0.0
        if p >= 50 and mm >= 0.1:
            next_rain_time = times[i]
            next_rain_prob = p
            break

    next_rain_day = None
    if next_rain_time is None:
        daily = om.get("daily") or {}
        daily_dates = daily.get("time") or []
        daily_probs = daily.get("precipitation_probability_max") or []
        for i, date in enumerate(daily_dates):
            dt = _parse_dt(date)
            if not dt or dt.date() <= now_local.date():
                continue
            p = _at(daily_probs, i)
            if p is not None and p >= 50:
                next_rain_day = (date, p)
                break

    def human_time(ts):
        dt = _parse_dt(ts)
        if not dt:
            return str(ts)
        if dt.date() == now_local.date():
            return "today " + dt.strftime("%H:%M")
        if dt.date() == (now_local + timedelta(days=1)).date():
            return "tomorrow " + dt.strftime("%H:%M")
        return dt.strftime("%a %d %b, %H:%M")

    if next_rain_time:
        next_rain = f"{human_time(next_rain_time)} (~{next_rain_prob:.0f}% chance)"
    elif next_rain_day:
        date, p = next_rain_day
        dt = _parse_dt(date)
        label = dt.strftime("%a %d %b") if dt else date
        next_rain = f"{label} ({p:.0f}% chance)"
    elif wa_next:
        next_rain = f"{wa_next[0][-5:]} (~{wa_next[1]:.0f}% chance)"
    else:
        next_rain = "No significant rain in the next 7 days"

    hourly_out = []
    for i in range(idx, min(idx + 12, len(times))):
        dt = _parse_dt(times[i])
        hourly_out.append({
            "time": times[i],
            "label": dt.strftime("%H:%M") if dt else times[i],
            "prob": _at(probs, i),
            "mm": _at(precs, i),
            "temp": _at(temps, i),
        })
    if not hourly_out:
        for h in wa_hourly[:12]:
            hourly_out.append({
                "time": h.get("time"),
                "label": (str(h.get("time") or ""))[-5:] or "—",
                "prob": h.get("prob"),
                "mm": h.get("mm"),
                "temp": h.get("temp"),
            })

    breakdown = []
    if om_prob is not None:
        breakdown.append(f"Open-Meteo {om_prob:.0f}%")
    if wa_prob is not None:
        breakdown.append(f"WeatherAPI {wa_prob:.0f}%")
    if owm_prob is not None:
        breakdown.append(f"OpenWeather {owm_prob:.0f}%")
    if tm_prob is not None:
        breakdown.append(f"Tomorrow.io {tm_prob:.0f}%")

    return {
        "rain_today": probability >= 40,
        "probability": probability,
        "expected_mm": expected_mm,
        "confidence": confidence,
        "thunder": thunder,
        "next_rain": next_rain,
        "hourly": hourly_out,
        "breakdown": " · ".join(breakdown) if breakdown else "no data",
        "fog_risk": fog_risk,
        "fog_note": fog_note,
    }


def _model_values(ens_daily, var, index):
    values = []
    for model in MODELS:
        seq = ens_daily.get(f"{var}_{model}")
        if not seq or index >= len(seq):
            continue
        value = to_float(seq[index])
        if value is not None:
            values.append(value)
    return values


def analyze_daily(sources, now_local):
    om = sources.get("open_meteo") or {}
    om_daily = om.get("daily") or {}
    ens_daily = ((sources.get("ensemble") or {}).get("daily") or {})
    wa_days = (((sources.get("weatherapi") or {}).get("forecast") or {}).get("forecastday") or [])
    wa_by_date = {}
    for day in wa_days:
        if day.get("date"):
            wa_by_date[day["date"]] = day

    hourly = om.get("hourly") or {}
    h_times = hourly.get("time") or []
    h_codes = hourly.get("weather_code") or []
    h_probs = hourly.get("precipitation_probability") or []
    thunder_dates = set()
    max_prob_by_date = {}
    for i, ts in enumerate(h_times):
        date = str(ts)[:10]
        code = _weather_code_at(h_codes, i)
        if code is not None and code >= 95:
            thunder_dates.add(date)
        p = _at(h_probs, i)
        if p is not None:
            max_prob_by_date[date] = max(max_prob_by_date.get(date, 0.0), p)

    dates = om_daily.get("time") or []
    rows = []
    today = now_local.date()
    for i, date in enumerate(dates):
        tmax_models = _model_values(ens_daily, "temperature_2m_max", i)
        tmin_models = _model_values(ens_daily, "temperature_2m_min", i)
        prob_models = _model_values(ens_daily, "precipitation_probability_max", i)
        mm_models = _model_values(ens_daily, "precipitation_sum", i)

        ens_tmax = _mean(tmax_models)
        ens_tmin = _mean(tmin_models)
        ens_prob = _mean(prob_models)
        ens_mm = _mean(mm_models)
        spread = (max(tmax_models) - min(tmax_models)) if len(tmax_models) > 1 else None

        wa = wa_by_date.get(date) or (wa_days[i] if i < len(wa_days) else {})
        wa_day = wa.get("day") or {}
        wa_tmax = to_float(wa_day.get("maxtemp_c"))
        wa_tmin = to_float(wa_day.get("mintemp_c"))
        wa_prob = to_float(wa_day.get("daily_chance_of_rain"))
        wa_mm = to_float(wa_day.get("totalprecip_mm"))

        tmax = blend([(ens_tmax, 0.60), (wa_tmax, 0.40)])
        if tmax is None:
            tmax = _at(om_daily.get("temperature_2m_max"), i)
        tmin = blend([(ens_tmin, 0.60), (wa_tmin, 0.40)])
        if tmin is None:
            tmin = _at(om_daily.get("temperature_2m_min"), i)

        rain_chance = blend([(ens_prob, 0.65), (wa_prob, 0.35)])
        if rain_chance is None:
            rain_chance = _at(om_daily.get("precipitation_probability_max"), i)
        if rain_chance is None:
            rain_chance = max_prob_by_date.get(date)

        mm = blend([(ens_mm, 0.70), (wa_mm, 0.30)])
        if mm is None:
            mm = _at(om_daily.get("precipitation_sum"), i)

        code = _weather_code_at(om_daily.get("weather_code"), i)
        if date in thunder_dates:
            code = 95
        elif code is not None and code < 51 and (mm or 0) >= 1.0:
            code = 61

        if code is not None:
            condition = WMO.get(int(code), ("Unknown", "❔"))[0]
        else:
            condition = (wa_day.get("condition") or {}).get("text") or "—"

        uv = _at(om_daily.get("uv_index_max"), i)
        if uv is None:
            uv = to_float(wa_day.get("uv"))
        sunrise = _at_text(om_daily.get("sunrise"), i) or ((wa.get("astro") or {}).get("sunrise"))
        sunset = _at_text(om_daily.get("sunset"), i) or ((wa.get("astro") or {}).get("sunset"))
        gust = _at(om_daily.get("wind_gusts_10m_max"), i)
        precip_hours = _at(om_daily.get("precipitation_hours"), i)

        if spread is None:
            confidence = "Medium"
        elif spread <= 1.5:
            confidence = "High"
        elif spread <= 3.0:
            confidence = "Medium"
        else:
            confidence = "Low"

        dt = _parse_dt(date)
        rows.append({
            "date": date,
            "label": dt.strftime("%d %b") if dt else str(date),
            "weekday": dt.strftime("%a") if dt else "",
            "is_today": bool(dt and dt.date() == today),
            "condition": condition,
            "code": int(code) if code is not None else None,
            "tmin": tmin,
            "tmax": tmax,
            "rain_chance": rain_chance,
            "mm": mm,
            "uv": uv,
            "sunrise": sunrise,
            "sunset": sunset,
            "gust": gust,
            "precip_hours": precip_hours,
            "confidence": confidence,
            "model_spread_c": spread,
        })
    return rows


def _at_text(seq, index):
    if not seq or index < 0 or index >= len(seq):
        return None
    value = seq[index]
    return str(value) if value is not None else None


# ---------------------------------------------------------------------------
# Air quality (CPCB / Indian bands)
# ---------------------------------------------------------------------------

CPCB_BANDS = [
    # (upper PM2.5 bound, AQI low, AQI high)
    (30.0, 0, 50),
    (60.0, 51, 100),
    (90.0, 101, 200),
    (120.0, 201, 300),
    (250.0, 301, 400),
    (float("inf"), 401, 500),
]


def cpcb_aqi_from_pm25(pm25):
    if pm25 is None or pm25 < 0:
        return None
    prev_hi = 0.0
    for hi, aqi_lo, aqi_hi in CPCB_BANDS:
        if pm25 <= hi:
            if hi == float("inf"):
                return 500
            ratio = (pm25 - prev_hi) / (hi - prev_hi) if hi > prev_hi else 0.0
            return int(round(aqi_lo + ratio * (aqi_hi - aqi_lo)))
        prev_hi = hi
    return 500


# Reverse mapping: CPCB sub-index -> pollutant concentration (µg/m³)
_CPCB_PM25_BANDS = [
    (50, 0, 30), (100, 30, 60), (200, 60, 90),
    (300, 90, 120), (400, 120, 250), (500, 250, 500),
]
_CPCB_PM10_BANDS = [
    (50, 0, 50), (100, 50, 100), (200, 100, 250),
    (300, 250, 350), (400, 350, 430), (500, 430, 600),
]


def cpcb_conc_from_subindex(sub, bands):
    if sub is None:
        return None
    prev_hi_s = 0
    for hi_s, lo_c, hi_c in bands:
        if sub <= hi_s:
            ratio = (sub - prev_hi_s) / (hi_s - prev_hi_s) if hi_s > prev_hi_s else 0.0
            return lo_c + ratio * (hi_c - lo_c)
        prev_hi_s = hi_s
    return bands[-1][2]


def aqi_category(aqi):
    if aqi is None:
        return "Unknown", "❔"
    if aqi <= 50:
        return "Good", "🟢"
    if aqi <= 100:
        return "Satisfactory", "🟡"
    if aqi <= 200:
        return "Moderate", "🟠"
    if aqi <= 300:
        return "Poor", "🔴"
    if aqi <= 400:
        return "Very Poor", "🟣"
    return "Severe", "⚫"


def _iaqi(data, key):
    item = (data.get("iaqi") or {}).get(key) or {}
    return to_float(item.get("v"))


def analyze_air_quality(sources, lat, lon):
    result = {
        "aqi": None,
        "category": "Unknown",
        "icon": "❔",
        "dominant": None,
        "station": None,
        "distance_km": None,
        "pm25": None,
        "pm10": None,
        "source": None,
        "advice": None,
    }

    # Model-based PM concentrations: Open-Meteo Air Quality (CAMS) is preferred,
    # then WeatherAPI, then OpenWeather.
    om_air = ((sources.get("om_air") or {}).get("current") or {})
    wa_air = (((sources.get("weatherapi") or {}).get("current") or {}).get("air_quality") or {})
    owm_air = (((sources.get("owm") or {}).get("air") or {}).get("list") or [{}])[0]
    owm_comp = owm_air.get("components") or {}

    pm25_conc = to_float(om_air.get("pm2_5"))
    pm10_conc = to_float(om_air.get("pm10"))
    if pm25_conc is None:
        pm25_conc = to_float(wa_air.get("pm2_5"))
    if pm10_conc is None:
        pm10_conc = to_float(wa_air.get("pm10"))
    if pm25_conc is None:
        pm25_conc = to_float(owm_comp.get("pm2_5"))
    if pm10_conc is None:
        pm10_conc = to_float(owm_comp.get("pm10"))
    result["pm25"] = pm25_conc
    result["pm10"] = pm10_conc

    # Nearest CPCB station via WAQI
    station_info = None
    waqi = sources.get("waqi")
    if waqi:
        data = waqi.get("data") or {}
        aqi = data.get("aqi")
        if isinstance(aqi, (int, float)) and not isinstance(aqi, bool):
            station = data.get("city") or {}
            geo = station.get("geo") or []
            distance = None
            if len(geo) == 2:
                try:
                    distance = haversine_km(lat, lon, float(geo[0]), float(geo[1]))
                except (TypeError, ValueError):
                    distance = None
            station_info = {
                "aqi": int(aqi),
                "dominant": data.get("dominentpol"),
                "name": station.get("name"),
                "distance_km": distance,
                "pm25": cpcb_conc_from_subindex(_iaqi(data, "pm25"), _CPCB_PM25_BANDS),
                "pm10": cpcb_conc_from_subindex(_iaqi(data, "pm10"), _CPCB_PM10_BANDS),
            }

    # Use a station only if it is reasonably close (<= 50 km); otherwise the
    # higher-resolution model estimate is more representative of this location.
    station_near = bool(station_info) and (
        station_info["distance_km"] is None or station_info["distance_km"] <= 50
    )
    if station_near:
        dist = station_info["distance_km"]
        src = f'CPCB station: {station_info["name"]}'
        if dist is not None:
            src += f' ({dist:.0f} km away)'
        result.update({
            "aqi": station_info["aqi"],
            "dominant": station_info["dominant"],
            "station": station_info["name"],
            "distance_km": dist,
            "source": src,
        })
        if station_info["pm25"] is not None:
            result["pm25"] = station_info["pm25"]
        if station_info["pm10"] is not None:
            result["pm10"] = station_info["pm10"]
    else:
        model_aqi = cpcb_aqi_from_pm25(result["pm25"])
        if model_aqi is not None:
            result.update({
                "aqi": model_aqi,
                "dominant": "pm25",
                "source": "Model estimate (CPCB bands)",
            })
            if station_info:
                result["station"] = station_info["name"]
                result["distance_km"] = station_info["distance_km"]
                if station_info["distance_km"] is not None:
                    result["source"] = (
                        f'Model estimate (nearest CPCB station {station_info["distance_km"]:.0f} km away)'
                    )
        elif station_info:
            dist = station_info["distance_km"]
            src = f'Nearest CPCB station: {station_info["name"]}'
            if dist is not None:
                src += f' ({dist:.0f} km away)'
            result.update({
                "aqi": station_info["aqi"],
                "dominant": station_info["dominant"],
                "station": station_info["name"],
                "distance_km": dist,
                "source": src,
            })
            if station_info["pm25"] is not None:
                result["pm25"] = station_info["pm25"]
            if station_info["pm10"] is not None:
                result["pm10"] = station_info["pm10"]

    category, icon = aqi_category(result["aqi"])
    result["category"] = category
    result["icon"] = icon
    result["advice"] = AQI_ADVICE.get(category)
    return result


# ---------------------------------------------------------------------------
# Alerts & recommendations
# ---------------------------------------------------------------------------

def build_alerts(current, rain, daily, aq):
    alerts = []
    today = daily[0] if daily else {}

    if rain["thunder"]:
        alerts.append({
            "icon": "⛈", "level": "high", "title": "Thunderstorm risk",
            "detail": "Thunderstorm activity indicated within the next 24 hours. Stay indoors during lightning.",
        })
    if rain["probability"] >= 70 and rain["expected_mm"] >= 10:
        alerts.append({
            "icon": "🌧", "level": "high", "title": "Heavy rain likely",
            "detail": f'~{rain["expected_mm"]:.1f} mm expected in 24h ({rain["probability"]:.0f}% chance). Avoid low-lying roads.',
        })
    elif rain["probability"] >= 60 or rain["expected_mm"] >= 5:
        alerts.append({
            "icon": "☔", "level": "medium", "title": "Rain likely",
            "detail": f'{rain["probability"]:.0f}% chance in the next 24 hours - carry an umbrella.',
        })

    tmax = today.get("tmax")
    feels = current.get("feels_like")
    if (tmax is not None and tmax >= 40) or (feels is not None and feels >= 42):
        alerts.append({
            "icon": "🥵", "level": "high", "title": "Heat alert",
            "detail": f"Max {fmt(tmax)} °C, feels like {fmt(feels)} °C. Avoid outdoor work 12-4 PM and drink water often.",
        })
    tmin = today.get("tmin")
    if tmin is not None and tmin <= 5:
        alerts.append({
            "icon": "🥶", "level": "high", "title": "Cold wave conditions",
            "detail": f"Min {fmt(tmin)} °C. Wear warm layers, especially early morning.",
        })

    gust = today.get("gust") or current.get("gust_kmh")
    if gust is not None and gust >= 50:
        alerts.append({
            "icon": "💨", "level": "medium", "title": "Strong winds",
            "detail": f"Gusts up to {fmt(gust)} km/h. Secure loose objects and drive carefully.",
        })

    vis = current.get("visibility_km")
    if vis is not None and vis < 1.0:
        alerts.append({
            "icon": "🌫", "level": "medium", "title": "Dense fog",
            "detail": f"Visibility ~{vis:.1f} km. Drive slowly and use fog lights.",
        })

    uv = today.get("uv")
    if uv is not None and uv >= 8:
        alerts.append({
            "icon": "☀️", "level": "medium", "title": "Very high UV",
            "detail": f"UV index {uv:.1f}. Use sunscreen and avoid direct sun around noon.",
        })

    aqi = aq.get("aqi")
    if aqi is not None and aqi >= 201:
        alerts.append({
            "icon": "😷", "level": "high", "title": "Poor air quality",
            "detail": f'AQI {aqi} ({aq.get("category")}). Wear an N95 mask outdoors and limit exertion.',
        })
    return alerts


def build_recommendations(current, rain, daily, aq, alerts):
    recs = []
    today = daily[0] if daily else {}
    prob = rain["probability"]

    if prob >= 70:
        recs.append(f"☔ Carry an umbrella - {prob:.0f}% chance of rain in the next 24 hours (next rain: {rain['next_rain']}).")
    elif prob >= 40:
        recs.append(f"🌦 Keep an umbrella handy - {prob:.0f}% chance of rain in the next 24 hours.")
    if rain["expected_mm"] >= 10:
        recs.append("🚧 Heavy rain possible - plan indoor activities and avoid waterlogged routes.")
    if rain["thunder"]:
        recs.append("⛈ Unplug sensitive electronics and avoid open fields during thunderstorms.")

    tmax = today.get("tmax")
    tmin = today.get("tmin")
    feels = current.get("feels_like")
    if (tmax is not None and tmax >= 38) or (feels is not None and feels >= 40):
        recs.append("🥤 High heat - drink water every 20-30 minutes and avoid 12-4 PM sun.")
    elif tmin is not None and tmin <= 10:
        recs.append("🧥 Cool night/morning ahead - keep a jacket or sweater handy.")
    elif (tmin is not None and tmin <= 5):
        recs.append("🧣 Cold conditions - wear warm layers, especially for children and elderly.")

    humidity = current.get("humidity")
    temp = current.get("temperature")
    if humidity is not None and temp is not None and humidity >= 80 and temp >= 28:
        recs.append("💧 High humidity - it will feel hotter; prefer ventilated or AC spaces.")

    wind = current.get("gust_kmh")
    if wind is not None and wind >= 40:
        recs.append("💨 Gusty winds expected - secure loose objects and be careful on two-wheelers.")
    uv = today.get("uv")
    if uv is not None and uv >= 6:
        recs.append(f"🧴 UV index {uv:.1f} - use SPF 30+ sunscreen if stepping out midday.")
    vis = current.get("visibility_km")
    if vis is not None and vis < 2.0:
        recs.append("🚗 Reduced visibility - drive with fog lights and keep distance.")

    aqi = aq.get("aqi")
    if aqi is not None and aqi >= 201:
        recs.append("😷 Air quality is poor - wear a mask outdoors, keep windows closed during peak traffic hours.")
    elif aqi is not None and aqi >= 101:
        recs.append("😷 Sensitive groups should limit prolonged outdoor activity today.")

    if not recs:
        recs.append("✅ Weather looks pleasant - a good day to be outside.")
    return recs


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def build_report(loc, sources, status):
    om = sources.get("open_meteo") or {}
    om_cur = om.get("current") or {}
    if not any([sources.get("open_meteo"), sources.get("owm"), sources.get("weatherapi")]):
        raise WeatherError("All weather sources failed - check internet connection or API keys.")

    offset = om.get("utc_offset_seconds") or 0
    now_local = _parse_dt(om_cur.get("time")) or datetime.now()
    now_epoch = int(now_local.replace(tzinfo=timezone.utc).timestamp()) - int(offset)

    loc["elevation"] = om.get("elevation")
    current = analyze_current(sources, now_local)
    rain = analyze_rain(sources, now_local, now_epoch)
    daily = analyze_daily(sources, now_local)
    aq = analyze_air_quality(sources, loc["lat"], loc["lon"])

    if daily:
        current["sunrise"] = daily[0].get("sunrise")
        current["sunset"] = daily[0].get("sunset")

    alerts = build_alerts(current, rain, daily, aq)
    recs = build_recommendations(current, rain, daily, aq, alerts)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "local_time": now_local.strftime("%d %b %Y, %H:%M"),
        "timezone_abbr": "IST" if om.get("timezone") == "Asia/Kolkata" else (om.get("timezone_abbreviation") or ""),
        "location": loc,
        "sources": status,
        "current": current,
        "rain": rain,
        "daily": daily,
        "air_quality": aq,
        "alerts": alerts,
        "recommendations": recs,
    }


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def print_table(headers, rows, widths):
    def cell(text, width):
        text = str(text)
        if len(text) > width:
            text = text[: width - 1] + "…"
        return text.ljust(width)

    print("  " + "  ".join(cell(h, w) for h, w in zip(headers, widths)))
    print("  " + "  ".join("─" * w for w in widths))
    for row in rows:
        print("  " + "  ".join(cell(c, w) for c, w in zip(row, widths)))


def section(title):
    print()
    print(f"  {title}")
    print("  " + "─" * 58)


def kv(label, value, note=""):
    line = f"  {label:<16} {value}"
    if note:
        line += f"   {note}"
    print(line)


def display_report(report, verbose=False):
    loc = report["location"]
    cur = report["current"]
    rain = report["rain"]
    daily = report["daily"]
    aq = report["air_quality"]

    line = "═" * 62
    print()
    print(line)
    place = loc.get("place") or loc.get("query")
    suffix = ""
    if loc.get("block") and str(loc["block"]).lower() != str(place).lower():
        suffix = f'  ({loc["block"]})'
    print(f"  🌤  WEATHER  ·  {place}{suffix}")
    where_bits = [p for p in [loc.get("district"), loc.get("state")] if p]
    if loc.get("pincode"):
        where_bits.append(f'PIN {loc["pincode"]}')
    if where_bits:
        print("      " + "  ·  ".join(where_bits))
    print(line)
    print(f'  🕒 {report["local_time"]} {report.get("timezone_abbr") or ""}')

    # Current conditions (simple)
    section("NOW")
    kv("Temperature", f'{fmt(cur["temperature"])} °C',
       f'(feels like {fmt(cur["feels_like"])} °C)')
    kv("Humidity", f'{fmt(cur["humidity"], 0)} %')
    kv("Visibility", f'{fmt(cur["visibility_km"])} km')
    kv("Cloud cover", f'{fmt(cur["cloud"], 0)} %', f'— {cur["condition"]}')
    kv("Wind", f'{fmt(cur["wind_kmh"])} km/h from {cur.get("wind_dir") or "—"}')
    sunrise = (cur.get("sunrise") or "")[-5:]
    sunset = (cur.get("sunset") or "")[-5:]
    if sunrise and sunset:
        kv("Sunrise/sunset", f"{sunrise} / {sunset}")

    # Rain and fog (simple)
    section("RAIN & FOG")
    kv("Rain chance", f'{rain["probability"]:.0f} %', "(next 24 hours)")
    kv("Expected rain", f'{rain["expected_mm"]:.1f} mm')
    kv("Next rain", rain["next_rain"])
    if rain.get("fog_risk") in (None, "None"):
        kv("Fog", "No fog expected")
    else:
        kv("Fog", f'{rain["fog_risk"]} — {rain.get("fog_note") or ""}')

    # 7-day forecast (simple table)
    if daily:
        section("7-DAY FORECAST")
        rows = []
        for day in daily:
            rc = f'{day["rain_chance"]:.0f}%' if day["rain_chance"] is not None else "—"
            weekday = day["weekday"] + ("*" if day.get("is_today") else "")
            rows.append([
                day["label"], weekday, day["condition"],
                fmt(day["tmin"], 0) + "°", fmt(day["tmax"], 0) + "°", rc,
            ])
        print_table(
            ["Date", "Day", "Weather", "Min", "Max", "Rain"],
            rows, [8, 4, 18, 5, 5, 5],
        )
        print("     * = today")

    # Air quality
    section("AIR QUALITY")
    if aq.get("aqi") is not None:
        kv("AQI", f'{aq["aqi"]} — {aq["category"]} {aq["icon"]}')
        if aq.get("pm25") is not None or aq.get("pm10") is not None:
            kv("PM2.5 / PM10", f'{fmt(aq.get("pm25"), 1)} / {fmt(aq.get("pm10"), 1)} µg/m³')
        if aq.get("source"):
            kv("Source", aq["source"])
        if aq.get("advice"):
            print(f'     {aq["advice"]}')
    else:
        print("  No air-quality data available for this location.")

    # Alerts (only when relevant)
    if report["alerts"]:
        section("ALERTS")
        for alert in report["alerts"]:
            print(f'  {alert["icon"]} {alert["title"]}: {alert["detail"]}')

    # Tips (short)
    recs = report["recommendations"]
    if recs:
        section("TIP")
        for rec in (recs if verbose else recs[:2]):
            print(f"  • {rec}")

    # Detailed view for power users
    if verbose:
        section("DETAILS")
        temps = cur.get("source_temps") or {}
        parts = [f"{k} {v:.1f}" for k, v in temps.items() if v is not None]
        if len(parts) > 1:
            kv("Temp sources", " · ".join(parts) + " °C")
        kv("Wind gusts", f'{fmt(cur["gust_kmh"])} km/h')
        kv("Pressure", f'{fmt(cur["pressure"], 0)} hPa')
        kv("Dew point", f'{fmt(cur["dew_point"])} °C')
        kv("Rain models", rain["breakdown"])
        kv("Confidence", rain["confidence"])
        if daily and daily[0].get("model_spread_c") is not None:
            kv("Model spread", f'±{daily[0]["model_spread_c"]:.1f} °C (today)')
        if rain.get("hourly"):
            print("\n  Hourly rain chance (next 12h):")
            for h in rain["hourly"][:12]:
                prob = h["prob"] if h["prob"] is not None else 0
                n = int(round(prob / 100 * 20))
                bar = "█" * n + "░" * (20 - n)
                mm = h["mm"] if h["mm"] is not None else 0
                print(f'    {h["label"]}  {prob:>3.0f}%  {bar}  {mm:.1f} mm')
        if daily:
            print("\n  Forecast detail:")
            rows = []
            for day in daily:
                rows.append([
                    day["label"], day["weekday"], fmt(day["mm"], 1), fmt(day["uv"], 1),
                    (f'{day["rain_chance"]:.0f}%' if day["rain_chance"] is not None else "—"),
                    {"High": "High", "Medium": "Med", "Low": "Low"}.get(day["confidence"], day["confidence"]),
                ])
            print_table(["Date", "Day", "mm", "UV", "Rain", "Conf"],
                        rows, [8, 4, 5, 5, 5, 5])
        failed = [f"{k}: {v}" for k, v in report["sources"].items() if v != "ok"]
        print("\n  Data sources:")
        for name, state in report["sources"].items():
            if state == "ok":
                print(f'    ✅ {name}')
        for item in failed:
            print(f'    ⚠️  {item[:70]}')

    print()
    print(line)
    print("  Data: Open-Meteo · MET Norway · OpenWeather · WeatherAPI ·")
    print("        Tomorrow.io · CPCB/WAQI  |  Not an official IMD warning.")
    print(line)


# ---------------------------------------------------------------------------
# Map (RainViewer radar overlay)
# ---------------------------------------------------------------------------

def rainviewer_latest():
    try:
        data = http_json("https://api.rainviewer.com/public/weather-maps.json", ttl=300)
    except FetchError:
        return None
    past = ((data.get("radar") or {}).get("past") or [])
    if not past:
        return None
    frame = past[-1]
    host = data.get("host") or "https://tilecache.rainviewer.com"
    return host + frame.get("path", "")


def create_map(report, loc):
    if folium is None:
        print("  ⚠️  folium is not installed - map skipped (pip install folium)")
        return None
    lat, lon = loc["lat"], loc["lon"]
    cur = report["current"]
    m = folium.Map(location=[lat, lon], zoom_start=10, tiles="CartoDB dark_matter",
                   control_scale=True)

    radar = rainviewer_latest()
    if radar:
        folium.TileLayer(
            tiles=f"{radar}/256/{{z}}/{{x}}/{{y}}/4/1_1.png",
            attr="RainViewer radar",
            name="Rain radar (latest frame)",
            overlay=True,
            opacity=0.6,
        ).add_to(m)

    popup = (
        f'<b>{loc["place"]}</b><br>'
        f'{cur["condition"]}<br>'
        f'🌡 {fmt(cur["temperature"])} °C (feels {fmt(cur["feels_like"])} °C)<br>'
        f'💧 {fmt(cur["humidity"], 0)}% · 🌬 {fmt(cur["wind_kmh"])} km/h<br>'
        f'☔ {report["rain"]["probability"]:.0f}% rain next 24h<br>'
        f'AQI {report["air_quality"]["aqi"] if report["air_quality"]["aqi"] is not None else "—"}'
    )
    folium.Marker(
        [lat, lon],
        popup=folium.Popup(popup, max_width=260),
        tooltip=loc["place"],
        icon=folium.Icon(color="red", icon="cloud"),
    ).add_to(m)
    folium.Circle([lat, lon], radius=1500, color="#3388ff", fill=False).add_to(m)
    folium.LayerControl().add_to(m)

    filename = f"weather_tracker_{slug(loc['place'])}_{datetime.now():%Y%m%d_%H%M%S}.html"
    m.save(filename)
    return filename


# ---------------------------------------------------------------------------
# Runner / CLI
# ---------------------------------------------------------------------------

def run_for_location(query, want_map=False, json_path=None, verbose=False):
    try:
        loc = resolve_location(query)
    except LocationError as exc:
        print(f"\n❌ {exc}")
        return None

    print(f'📍 {query} -> {loc["place"]}, {loc["district"]}, {loc["state"]}')
    sources, status = fetch_all_sources(loc["lat"], loc["lon"])
    try:
        report = build_report(loc, sources, status)
    except WeatherError as exc:
        print(f"❌ {exc}")
        return None

    display_report(report, verbose=verbose)

    if want_map:
        map_file = create_map(report, loc)
        if map_file:
            print(f"✅ Radar map saved: {map_file}")

    if json_path:
        try:
            Path(json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            print(f"✅ JSON report saved: {json_path}")
        except OSError as exc:
            print(f"⚠️  Could not save JSON: {exc}")

    return report


def banner():
    print(r"""
    ╔══════════════════════════════════════════════════════════════╗
    ║        🌤️  WEATHER FOR INDIA  —  simple & accurate  🌧️       ║
    ║                                                              ║
    ║  Temperature · Humidity · Visibility · Cloud cover · Rain    ║
    ║  7-day forecast · AQI · Fog chance · Barish kab hogi         ║
    ║                                                              ║
    ║  6 sources: Open-Meteo, MET Norway, OpenWeather,             ║
    ║  WeatherAPI, Tomorrow.io, CPCB/WAQI  (ek fail ho toh baaki)  ║
    ╚══════════════════════════════════════════════════════════════╝
    """)


def interactive():
    banner()
    while True:
        try:
            raw = input("\n📍 City ya 6-digit PIN code daalein (exit = quit): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n👋 Bye!")
            break
        if not raw:
            continue
        if raw.lower() in ("exit", "quit", "q"):
            print("👋 Thank you for using Smart Weather System!")
            break

        run_for_location(raw)

        try:
            again = input("\n🔄 Aur location check karein? (y/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            break
        if again not in ("y", "yes"):
            break


def main():
    global CACHE_ENABLED
    parser = argparse.ArgumentParser(description="Smart Weather System for India (v2)")
    parser.add_argument("locations", nargs="*", help="City names or 6-digit PIN codes")
    parser.add_argument("--map", action="store_true", help="Save radar map HTML")
    parser.add_argument("--json", metavar="FILE", help="Save full report as JSON")
    parser.add_argument("--verbose", action="store_true", help="Show detailed source/model info")
    parser.add_argument("--no-cache", action="store_true", help="Bypass local API cache")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args()

    if args.no_cache:
        CACHE_ENABLED = False

    if not args.locations:
        interactive()
        return

    multiple = len(args.locations) > 1
    for i, loc in enumerate(args.locations):
        json_path = None
        if args.json:
            base = Path(args.json)
            if multiple:
                suffix = base.suffix or ".json"
                json_path = str(base.with_name(f"{base.stem}_{i + 1}{suffix}"))
            else:
                json_path = str(base)
        run_for_location(loc, want_map=args.map, json_path=json_path, verbose=args.verbose)


if __name__ == "__main__":
    main()
