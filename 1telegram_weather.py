#!/usr/bin/env python3
"""WEATHER.py se data lekar Telegram par chhota weather message bhejta hai."""
import os
import sys

import requests

import WEATHER as w

PIN = os.getenv("WEATHER_PIN") or "721515"


def num(value, digits=0):
    return "—" if value is None else f"{value:.{digits}f}"


def build_message(r):
    loc, cur, rain, aq = r["location"], r["current"], r["rain"], r["air_quality"]
    today = next((d for d in r["daily"] if d["is_today"]), {})

    lines = [
        f"🌤 Aaj ka Mausam: {loc['place']} ({PIN})",
        f"🕒 {r['local_time']} IST",
        "",
        f"🌡 Abhi: {num(cur['temperature'])}°C (feels {num(cur['feels_like'])}°C)",
        f"↕️ Min/Max: {num(today.get('tmin'))}°C / {num(today.get('tmax'))}°C",
        f"☁️ Aasman: {cur['condition']} (cloud {num(cur['cloud'])}%)",
        f"💧 Humidity: {num(cur['humidity'])}%",
        f"☔ Baarish (24 ghante): {num(rain['probability'])}%, {num(rain['expected_mm'], 1)} mm",
    ]
    next_rain = rain["next_rain"]
    if next_rain.startswith("No significant"):
        next_rain = "7 din mein khaas baarish ka chance nahi"
    lines.append(f"⏰ Agli baarish: {next_rain}")

    vis = cur.get("visibility_km")
    if vis is not None and vis < 4:
        lines.append(f"🌫 Kohra/dhund: visibility {vis:.1f} km")

    if aq.get("aqi") is not None:
        lines.append(f"😷 AQI: {aq['aqi']} ({aq['category']}) {aq['icon']}")

    if r["alerts"]:
        lines.append("")
        lines += [f"⚠️ {a['title']}: {a['detail']}" for a in r["alerts"]]

    lines += ["", "📅 7 din (min/max, baarish):"]
    for d in r["daily"][:7]:
        icon = w.WMO.get(d["code"], ("", "❔"))[1]
        lines.append(
            f"{d['weekday']} {d['label']}: {icon} {num(d['tmin'])}/{num(d['tmax'])}°, "
            f"☔ {num(d['rain_chance'])}%"
        )

    return "\n".join(lines)


def send(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_IDS"].strip()
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=20,
        )
    except requests.RequestException as exc:
        sys.exit(f"Telegram connection error: {type(exc).__name__}")
    if not resp.ok:
        sys.exit(f"Telegram error {resp.status_code}: {resp.text}")


def main():
    loc = w.resolve_location(PIN)
    sources, status = w.fetch_all_sources(loc["lat"], loc["lon"])
    message = build_message(w.build_report(loc, sources, status))
    print(message)
    send(message)
    print("\n✅ Message bhej diya")


if __name__ == "__main__":
    main()
