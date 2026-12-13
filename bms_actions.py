#!/usr/bin/env python3
"""
BookMyShow showtimes via internal API — GitHub Actions version.

Endpoint (web app yahi use karta hai):
  GET https://in.bookmyshow.com/api/movies-data/v5/showtimes-by-event/primary-dynamic

Secrets (GitHub repo settings me add karo, file me nahi):
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_IDS   (comma separated)

Commands:
  python3 bms_actions.py --dump   # abhi ke shows print karo
  python3 bms_actions.py --once   # ek check karke exit (Actions)
"""

import json
import os
import sys
import time
import random
from pathlib import Path

try:
    from curl_cffi import requests
except ImportError:
    raise SystemExit("Pehle install karo: pip install curl_cffi")


# ==========================================
#              CONFIGURATION
# ==========================================

# Sirf GitHub Secrets se — code me token kabhi nahi.
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

CHAT_IDS = [
    chat_id.strip()
    for chat_id in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",")
    if chat_id.strip()
]

EVENT_CODE = "ET00526347"
REF_EVENT_CODE = "ET00526347"
DATE_CODE = "20261217"
REGION_CODE = "KGPR"          # Kharagpur
LANGUAGE = "hindi"

INTERVAL = int(os.environ.get("CHECK_INTERVAL", "900"))

ONCE = "--once" in sys.argv
DUMP = "--dump" in sys.argv

BASE = Path(__file__).resolve().parent
STATE = BASE / "bms_state.json"

API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v5/"
    "showtimes-by-event/primary-dynamic"
)

PAGE_URL = (
    "https://in.bookmyshow.com/movies/kharagpur/avengers-doomsday/"
    f"buytickets/{EVENT_CODE}/{DATE_CODE}"
    f"?etCodes={EVENT_CODE}&language={LANGUAGE}"
    f"&refEventCode={REF_EVENT_CODE}"
)

PARAMS = {
    "etCodes": EVENT_CODE,
    "dateCode": DATE_CODE,
    "isDesktop": "true",
    "regionCode": REGION_CODE,
    "xLocationShared": "false",
    "memberId": "",
    "lsId": "",
    "subCode": "",
    "appCode": "WEB",
    "language": LANGUAGE,
    "refEventCode": REF_EVENT_CODE,
}

# Ye teen headers ke bina API 400 deta hai.
HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://in.bookmyshow.com",
    "Referer": PAGE_URL,
    "x-app-code": "WEB",
    "x-region-code": REGION_CODE,
    "x-location-shared": "false",
}


# ==========================================
#              API + PARSER
# ==========================================

def fetch():
    session = requests.Session(impersonate="chrome")

    response = session.get(
        API_URL,
        params=PARAMS,
        headers=HEADERS,
        timeout=40,
    )

    # GitHub ke datacenter IP par kabhi Cloudflare block karta hai.
    # Us case me homepage se cookies leke ek baar retry karte hain.
    if response.status_code in (401, 403, 429):
        try:
            session.get(
                "https://in.bookmyshow.com/",
                headers={"Accept": "text/html"},
                timeout=40,
            )
        except Exception:
            pass

        response = session.get(
            API_URL,
            params=PARAMS,
            headers=HEADERS,
            timeout=40,
        )

    if response.status_code in (401, 403, 429):
        raise RuntimeError(f"Blocked (HTTP {response.status_code})")

    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    return extract(response.json())


def extract(payload):
    data = payload.get("data") or {}
    widgets = data.get("showtimeWidgets")

    if widgets is None:
        error = (payload.get("metadata") or {}).get("error") or {}
        raise ValueError(error.get("message") or "showtimeWidgets missing")

    shows = {}

    def walk(node, venue=None):
        if isinstance(node, dict):
            info = node.get("additionalData") or {}

            if isinstance(info, dict):
                if info.get("venueName"):
                    venue = info["venueName"]

                if info.get("showTime") and venue:
                    key = (
                        f"{venue} | {info['showTime']} | "
                        f"{info.get('attributes', '')}"
                    )
                    shows[key] = {
                        "venue": venue,
                        "time": info.get("showTime", ""),
                        "datetime": info.get("showDateTime", ""),
                        "attributes": info.get("attributes", ""),
                        "session": info.get("sessionId", ""),
                        "available": str(
                            info.get("availStatus", "0")
                        ) == "1",
                    }

            for value in node.values():
                walk(value, venue)

        elif isinstance(node, list):
            for value in node:
                walk(value, venue)

    walk(widgets)
    return shows


# ==========================================
#                 LOGGER
# ==========================================

def log(message):
    now = time.strftime("[%d-%m-%Y %H:%M:%S]")
    print(now, message, flush=True)


# ==========================================
#           TELEGRAM NOTIFICATION
# ==========================================

def notify(message):
    sent = 0

    for chat_id in CHAT_IDS:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": message[:4096],
                    "disable_web_page_preview": True,
                },
                impersonate="chrome",
                timeout=25,
            )

            if not response.ok or not response.json().get("ok"):
                raise ValueError("Telegram rejected message")

            log(f"Notification sent: {chat_id}")
            sent += 1

        except Exception as error:
            log(f"Notification failed: {chat_id} ({error})")

    if sent == 0:
        raise RuntimeError("All Telegram notifications failed")


# ==========================================
#              STATE STORAGE
# ==========================================

def load_state():
    if not STATE.exists():
        return None

    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_state(shows):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(shows, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(STATE)


# ==========================================
#              MESSAGE BUILDING
# ==========================================

def format_show(info, icon=None):
    if icon is None:
        icon = "🟢" if info["available"] else "🔴"
    attributes = info.get("attributes", "")
    extra = f" | {attributes}" if attributes else ""
    return f"{icon} {info['venue']} | {info['time']}{extra}"


def build_message(previous, current):
    if previous is None:
        available = sum(1 for show in current.values() if show["available"])
        sold_out = len(current) - available

        message = (
            "🟢 BOOKMYSHOW MONITOR STARTED"
            "\n\n🎬 Avengers: Doomsday"
            "\n📍 Kharagpur"
            "\n📅 17 December 2026"
            "\n🎥 Hindi 3D"
            f"\n\n🟢 Available: {available}"
            f"\n🔴 Sold out: {sold_out}"
            f"\n🎟️ Total shows: {len(current)}"
            "\n\n"
            + "\n".join(
                format_show(current[key])
                for key in sorted(current)
            )
        )
        return message

    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    now_available = sorted(
        key for key in current
        if key in previous
        and not previous[key]["available"]
        and current[key]["available"]
    )
    now_sold_out = sorted(
        key for key in current
        if key in previous
        and previous[key]["available"]
        and not current[key]["available"]
    )

    if not (added or removed or now_available or now_sold_out):
        return None

    message = "🚨 BOOKMYSHOW UPDATE!"

    if added:
        message += (
            "\n\n🟢 NEW SHOWS ADDED:\n"
            + "\n".join(format_show(current[key]) for key in added)
        )

    if now_available:
        message += (
            "\n\n🟡 NOW AVAILABLE:\n"
            + "\n".join(format_show(current[key]) for key in now_available)
        )

    if now_sold_out:
        message += (
            "\n\n🔴 SOLD OUT NOW:\n"
            + "\n".join(format_show(current[key]) for key in now_sold_out)
        )

    if removed:
        message += (
            "\n\n⚪ SHOWS REMOVED:\n"
            + "\n".join(
                format_show(previous[key], "⚪") for key in removed
            )
        )

    message += f"\n\n🎟️ BOOK TICKETS:\n{PAGE_URL}"
    return message


# ==========================================
#                  MAIN
# ==========================================

def main():
    if DUMP:
        shows = fetch()
        for key in sorted(shows):
            print(format_show(shows[key]))
        print(f"\nTotal: {len(shows)}")
        return

    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN secret missing")

    if not CHAT_IDS:
        raise SystemExit("TELEGRAM_CHAT_IDS secret missing")

    previous = load_state()
    errors = 0
    last_error = None

    log("=" * 45)
    log("BOOKMYSHOW API MONITOR STARTED")
    log("Movie: Avengers: Doomsday | Kharagpur | 17 Dec 2026")
    log(f"Interval: {INTERVAL} seconds")
    log(f"Telegram recipients: {len(CHAT_IDS)}")
    log("=" * 45)

    while True:
        try:
            log("Checking API...")
            current = fetch()

            available = sum(
                1 for show in current.values() if show["available"]
            )
            log(
                f"{len(current)} shows detected "
                f"({available} available)"
            )

            message = build_message(previous, current)

            if message:
                notify(message)
                save_state(current)
                previous = current
                log("Notification processed")
            else:
                log("No changes detected")

            errors = 0
            delay = INTERVAL

        except Exception as error:
            errors += 1
            last_error = str(error)
            log(f"Error: {error}")
            delay = min(INTERVAL * 2 ** min(errors, 3), 7200)

        if ONCE:
            break

        delay += random.randint(-60, 60)
        delay = max(60, delay)
        log(f"Next check in {delay} seconds")
        time.sleep(delay)

    if ONCE and errors:
        try:
            notify(
                "⚠️ BookMyShow API check failed\n\n"
                f"Error: {last_error}\n\n"
                "Cloudflare IP ko block kar "
                "raha hai. Lagbhag sare ip block ho chuka hai.Still trying to bypass! patch.lua relaunch kar raha hu, agar phir bhi error aata hai toh manually action run karna padega."
            )
        except Exception:
            pass

        raise SystemExit(1)


if __name__ == "__main__":
    main()
