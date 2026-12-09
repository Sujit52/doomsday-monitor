import os
import re
import json
import time
import sys
from pathlib import Path
from datetime import datetime
from bs4 import BeautifulSoup


# ==========================================
#           TELEGRAM CONFIGURATION
# ==========================================

BOT_TOKEN = "8353392063:AAEXe0Y0lCH3mZb_Ecn6gZ6QfDefHBuT_jA"

CHAT_IDS = [
    "8396195817",
    "5113741259",
    # "THIRD_CHAT_ID",
]

# Checking interval in seconds
INTERVAL = 900

# False = Browser visible
# True = Browser hidden
HEADLESS = True

# ==========================================
#           BOOKMYSHOW CONFIGURATION
# ==========================================

BASE = Path(__file__).resolve().parent

# Cloudflare plain headless Chromium ko 403 deta hai.
# Real browser jaisa identity dena zaroori hai.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Termux/Android par Chromium ka apna (mobile) UA zyada natural hota hai.
# Agar Cloudflare desktop UA se pareshan kare to:
#   export BMS_UA_MODE=default
if os.environ.get("BMS_UA_MODE", "").lower() == "default":
    USER_AGENT = None
else:
    USER_AGENT = os.environ.get("BMS_USER_AGENT", DEFAULT_USER_AGENT)

# Termux me Playwright ke saath system Chromium use karne ke liye.
# Desktop par khali chhod do.
CHROMIUM_EXECUTABLE = os.environ.get(
    "CHROMIUM_EXECUTABLE", ""
).strip() or None

# Termux ke kuch devices par Chromium multi-process crash karta hai.
#   export BMS_SINGLE_PROCESS=1
SINGLE_PROCESS = os.environ.get("BMS_SINGLE_PROCESS") == "1"

BLOCK_CODES = (401, 403, 429)

# Kitne consecutive blocks ke baad Telegram par alert bhejna hai
FAIL_ALERT_AFTER = 3

URL = (
    "https://in.bookmyshow.com/movies/kharagpur/"
    "avengers-doomsday/buytickets/ET00526347/20261217"
    "?etCodes=ET00526347&language=hindi"
    "&refEventCode=ET00526347"
)

STATE = BASE / "doom_state_v2.json"

ROW = ".sc-e8nk8f-4"
NAME = ".sc-1qdowf4-0"
SHOW = '[role="button"][aria-label]'

PATTERN = re.compile(
    r"^\d{1,2}:\d{2}\s*(AM|PM)(?:,|$)",
    re.I
)


# ==========================================
#              HTML PARSER
# ==========================================

def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(ROW)

    if not rows:
        raise ValueError("Cinema rows missing")

    result = set()

    for row in rows:
        name = row.select_one(NAME)

        if not name:
            raise ValueError("Cinema name missing")

        shows = [
            b["aria-label"].strip()
            for b in row.select(SHOW)
            if PATTERN.match(b["aria-label"].strip())
        ]

        if not shows:
            raise ValueError("Showtimes missing")

        result.update(
            name.get_text(" ", strip=True) + " | " + show
            for show in shows
        )

    return result


# ==========================================
#                 LOGGER
# ==========================================

def log(msg):
    now = datetime.now().strftime("[%d-%m-%Y %H:%M:%S]")
    print(now, msg, flush=True)


# ==========================================
#           TELEGRAM NOTIFICATION
# ==========================================

def notify(msg):
    import requests

    failed = []

    for chat_id in CHAT_IDS:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": msg[:4096],
                    "disable_web_page_preview": True
                },
                timeout=25
            )

            if not response.ok or not response.json().get("ok"):
                raise ValueError("Telegram API rejected message")

            log(f"Notification sent to: {chat_id}")

        except Exception:
            failed.append(chat_id)
            log(f"Notification failed for: {chat_id}")

    if len(failed) == len(CHAT_IDS):
        raise RuntimeError("All Telegram notifications failed")


# ==========================================
#              STATE STORAGE
# ==========================================

def save_state(current):
    tmp = STATE.with_suffix(".tmp")

    tmp.write_text(
        json.dumps(sorted(current), indent=2),
        encoding="utf-8"
    )

    tmp.replace(STATE)


def load_state():
    if STATE.exists():
        return set(
            json.loads(
                STATE.read_text(encoding="utf-8")
            )
        )

    return None


# ==========================================
#              BROWSER SETUP
# ==========================================

def launch_browser(p):
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
    ]

    if SINGLE_PROCESS:
        args.append("--single-process")

    launch_kwargs = {
        "headless": HEADLESS,
        "args": args,
    }

    if CHROMIUM_EXECUTABLE:
        launch_kwargs["executable_path"] = CHROMIUM_EXECUTABLE

    try:
        browser = p.chromium.launch(**launch_kwargs)
    except Exception:
        # Termux: Playwright ke apne browser binaries nahi chalte,
        # wahan system ka Chromium use karna padta hai.
        termux_chromium = "/data/data/com.termux/files/usr/bin/chromium-browser"

        if "executable_path" in launch_kwargs or not Path(termux_chromium).exists():
            raise

        launch_kwargs["executable_path"] = termux_chromium
        browser = p.chromium.launch(**launch_kwargs)

    context_kwargs = {
        "locale": "en-IN",
        "timezone_id": "Asia/Kolkata",
        "viewport": {"width": 1366, "height": 900},
        "extra_http_headers": {
            "Accept-Language": "en-IN,en;q=0.9",
        },
    }

    if USER_AGENT:
        context_kwargs["user_agent"] = USER_AGENT

    context = browser.new_context(**context_kwargs)

    # navigator.webdriver ko hide karo, warna Cloudflare bot samajh leta hai
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', "
        "{get: () => undefined})"
    )

    return browser, context


# ==========================================
#              MAIN MONITOR
# ==========================================

def main():
    from playwright.sync_api import sync_playwright

    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise SystemExit("Please configure BOT_TOKEN")

    if not CHAT_IDS or "YOUR_CHAT_ID_HERE" in CHAT_IDS:
        raise SystemExit("Please configure CHAT_IDS")

    previous = load_state()

    log("=" * 45)
    log("BOOKMYSHOW MONITOR STARTED")
    log("Movie: Avengers: Doomsday")
    log("Location: Kharagpur")
    log("Date: 17 December 2026")
    log("Format: Hindi 3D")
    log(f"Interval: {INTERVAL} seconds")
    log(f"Telegram recipients: {len(CHAT_IDS)}")
    log("=" * 45)

    with sync_playwright() as p:

        browser, context = launch_browser(p)
        page = context.new_page()

        failures = 0
        blocked = 0
        alert_sent = False
        pending = None

        try:
            while True:
                try:

                    log("Checking BookMyShow...")

                    response = page.goto(
                        URL,
                        wait_until="domcontentloaded",
                        timeout=60000,
                        referer="https://in.bookmyshow.com/"
                    )

                    # Block mila to pehle homepage "warm-up" karke
                    # ek baar aur try karo, band mat karo.
                    if response and response.status in BLOCK_CODES:

                        log(
                            f"Blocked ({response.status}); "
                            "homepage warm-up ke baad retry..."
                        )

                        try:
                            page.goto(
                                "https://in.bookmyshow.com/",
                                wait_until="domcontentloaded",
                                timeout=60000
                            )
                            page.wait_for_timeout(4000)

                            response = page.goto(
                                URL,
                                wait_until="domcontentloaded",
                                timeout=60000,
                                referer="https://in.bookmyshow.com/"
                            )
                        except Exception as e:
                            log(f"Warm-up failed: {e}")

                    if response and response.status in BLOCK_CODES:
                        raise ValueError(
                            f"Access restricted ({response.status})"
                        )

                    if response and response.status >= 400:
                        raise ValueError(f"HTTP {response.status}")

                    page.locator(ROW).first.wait_for(
                        timeout=30000
                    )

                    page.wait_for_timeout(2000)

                    if (
                        "20261217" not in page.url
                        or "Hindi - 3D" not in page.locator("body").inner_text()
                    ):
                        raise ValueError("Unexpected date or format")

                    # Collect cinema rows while scrolling

                    current = set()

                    for i in range(100):

                        current.update(
                            parse(page.content())
                        )

                        done = page.locator(
                            ".ReactVirtualized__Grid.ReactVirtualized__List"
                        ).first.evaluate(
                            """
                            e => {
                                const old = e.scrollTop;
                                e.scrollTop += Math.max(
                                    100,
                                    e.clientHeight * 0.7
                                );
                                return e.scrollTop === old;
                            }
                            """
                        )

                        if done:
                            break

                        page.wait_for_timeout(500)

                    else:
                        raise ValueError("Cinema list scan incomplete")

                    log(f"{len(current)} shows detected")

                    # First run or confirmed change

                    if previous is None or (
                        current != previous and current == pending
                    ):

                        added = (
                            current
                            if previous is None
                            else current - previous
                        )

                        removed = (
                            set()
                            if previous is None
                            else previous - current
                        )

                        old_cinemas = {
                            item.split(" | ", 1)[0]
                            for item in (previous or set())
                        }

                        new_cinemas = {
                            item.split(" | ", 1)[0]
                            for item in current
                        }

                        added_cinemas = new_cinemas - old_cinemas

                        if previous is None:
                            msg = "🟢 BOOKMYSHOW MONITOR STARTED"
                        else:
                            msg = "🚨 BOOKMYSHOW UPDATE!"

                        msg += (
                            "\n\n🎬 Avengers: Doomsday"
                            "\n📍 Kharagpur"
                            "\n📅 17 December 2026"
                            "\n🎥 Hindi 3D"
                            f"\n🎭 Total cinemas: {len(new_cinemas)}"
                            f"\n🎟️ Total shows: {len(current)}"
                        )

                        if previous is not None and added_cinemas:
                            msg += (
                                "\n\n🏢 NEW CINEMA ADDED:\n"
                                + "\n".join(sorted(added_cinemas))
                            )

                        if added:
                            msg += (
                                "\n\n🟢 "
                                + (
                                    "CURRENT SHOWS:"
                                    if previous is None
                                    else "NEW SHOWS ADDED:"
                                )
                                + "\n"
                                + "\n".join(sorted(added))
                            )

                        if removed:
                            msg += (
                                "\n\n🔴 REMOVED SHOWS:\n"
                                + "\n".join(sorted(removed))
                            )

                        msg += "\n\n🎟️ BOOK TICKETS:\n" + URL

                        notify(msg)

                        save_state(current)

                        previous = current

                        log("Telegram notification processed")

                    elif current != previous:

                        log(
                            "Possible change detected. "
                            "Waiting for next check to confirm."
                        )

                    else:

                        log("No changes detected")

                    pending = current
                    failures = 0
                    blocked = 0
                    alert_sent = False

                except Exception as e:

                    pending = None
                    failures += 1

                    if "Access restricted" in str(e):
                        blocked += 1
                    else:
                        blocked = 0

                    log(f"Error: {e}")

                    # Lagataar block ho raha hai to Telegram par batao,
                    # taaki tumhe pata rahe script zinda hai par blocked hai.
                    if blocked >= FAIL_ALERT_AFTER and not alert_sent:
                        try:
                            notify(
                                "⚠️ BOOKMYSHOW MONITOR BLOCKED\n\n"
                                f"Cloudflare ne {blocked} baar lagataar block kiya.\n"
                                "Script chalu hai aur retry karta rahega, "
                                "lekin abhi shows check nahi ho pa rahe.\n\n"
                                "Agar zyada der tak aisa rahe to:\n"
                                "• HEADLESS = False karke ek baar chalao\n"
                                "• Ya thodi der baad script dobara start karo"
                            )
                            alert_sent = True
                        except Exception:
                            log("Block alert bhejne me error aayi")

                if blocked:
                    # Block ke case me jaldi-jaldi retry (2, 4, 8... min)
                    delay = min(120 * 2 ** min(blocked - 1, 3), 900)
                else:
                    delay = min(
                        INTERVAL * 2 ** min(failures, 4),
                        1800
                    )

                log(f"Next check in {delay} seconds")

                time.sleep(delay)

        except KeyboardInterrupt:

            log("Monitor stopped")

        finally:

            browser.close()


# ==========================================
#               START SCRIPT
# ==========================================

if __name__ == "__main__":

    if len(sys.argv) == 3 and sys.argv[1] == "--test":

        html = Path(sys.argv[2]).read_text(
            encoding="utf-8"
        )

        print("\n".join(sorted(parse(html))))

    elif len(sys.argv) == 2 and sys.argv[1] == "--telegram-test":

        notify(
            "✅ Telegram notification test successful!\n\n"
            "🎬 Avengers: Doomsday Monitor"
        )

    else:

        main()
