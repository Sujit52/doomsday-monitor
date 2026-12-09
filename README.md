# 🎬 BookMyShow Telegram Monitor

A Python-based cinema and showtime change monitor with Telegram notifications and GitHub Actions integration.

![Python](https://img.shields.io/badge/Python-3.12-blue)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-green)
![Telegram](https://img.shields.io/badge/Notifications-Telegram-26A5E4)
![Status](https://img.shields.io/badge/Cloud%20access-Unverified-orange)

> **Current status:** Desktop graphical browser monitoring has worked previously. A GitHub-hosted headless connectivity test returned HTTP 403 (Cloudflare). The supplied Actions version has not been verified successfully. Keep scheduled monitoring disabled while access is restricted; respect the website's terms and access controls.

## Features

- Detect newly listed cinemas and showtimes.
- Detect removed showtimes.
- Send Telegram alerts to multiple chat IDs.
- Track previous listings using a JSON state file.
- Support manual GitHub Actions execution and a configurable schedule.
- Report access errors and failed single-run checks.
- Support offline HTML parser testing.

## Default movie configuration

| Setting | Value |
| --- | --- |
| Movie | Avengers: Doomsday |
| Location | Kharagpur |
| Date | 17 December 2026 |
| Format | Hindi 3D |
| Workflow schedule | Every 30 minutes (configured, not recommended while blocked) |

## How it works

```text
GitHub Actions / local execution
        ↓
Load previous JSON state
        ↓
Read permitted BookMyShow listings
        ↓
Compare cinemas and showtimes
        ↓
Send Telegram alert when changed
        ↓
Save updated JSON state
```

The Actions version uses `--once` to perform a single monitoring cycle. It compares a successful snapshot against the saved state immediately. Local continuous mode requires two matching changed snapshots. The first successful run without saved state sends the current listings.

## Repository structure

```text
.github/workflows/monitor.yml  # Workflow configuration
doom2_actions.py              # Python monitor
doom_state_v2.json            # Generated state file
README.md                     # Documentation
.gitignore                    # Local secret exclusions
```

## Setup

1. Create a GitHub repository and upload the Python file at its root.
2. Place the workflow at `.github/workflows/monitor.yml`. Remove its `schedule` section or keep the workflow disabled until permitted access is established.
3. Create a Telegram bot using BotFather and start a conversation with it using `/start`. For groups or channels, grant the bot appropriate permissions.
4. Open repository **Settings → Secrets and variables → Actions → New repository secret**.
5. Create the following repository secrets:

| Secret | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Your Telegram bot token |
| `TELEGRAM_CHAT_IDS` | Comma-separated chat IDs, e.g. `123456789,987654321` |

Never commit real tokens or chat IDs into public source files. The workflow is configured with `contents: write` to save the state file; repository rules must permit that write.

## Local Telegram test

Install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install playwright beautifulsoup4 requests
```

Set credentials privately in your shell environment, then run:

```bash
python doom2_actions.py --telegram-test
```

This test does not access BookMyShow.

## Offline parser test

```bash
python doom2_actions.py --test doom_page.html
```

Use a previously saved, legitimately obtained HTML file. The parser depends on the page's current HTML selectors.

## Scheduling and state

The supplied workflow contains a 30-minute cron schedule and a manual trigger. GitHub scheduled runs can be delayed. The JSON state is committed back to the repository after changes; a public repository therefore exposes the saved cinema and showtime data.

Do not enable recurring checks while the website rejects access. Stop on HTTP 401, 403 or 429 and use official booking notifications or obtain permission before resuming automation.

## Limitations

- Cloud-hosted access is not confirmed; a previous test returned Cloudflare HTTP 403.
- The supplied browser setup and retry logic require review to ensure they respect website access controls before deployment.
- HTML changes may break cinema and showtime extraction.
- Identical cinema, time and format entries cannot distinguish hidden auditorium identifiers.
- Seat availability and ticket purchases are not monitored.
- Partial Telegram delivery failures are logged but not individually retried.
- A single-run snapshot can produce false change alerts if listings are incomplete.
- This project is unofficial and is not affiliated with BookMyShow or Telegram.
