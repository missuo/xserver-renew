# XServer VPS Auto-Renewal

Automatically log into XServer's control panel and renew the free VPS before it expires.

## ⚠️ Disclaimer

This project is for learning web automation only. Using it may violate the target site's terms of service, including but not limited to:
- Prohibition on automated access
- Prohibition on bypassing security checks

**You assume all risks** including account suspension or service termination. Read the relevant terms of service before using.

## Features

- Login with persistent cookies — the new-environment 2FA only needs to be solved manually once
- Reads the VPS expiry date and **exits early when more than 1 day remains**, so it never burns OCR / Turnstile budget out of the renewal window
- Solves the hiragana CAPTCHA via a community-shared, XServer-trained OCR API (free, ~2s)
- Anthropic Claude vision as an OCR fallback (only used when the bundled OCR service is down)
- Solves Cloudflare Turnstile via YesCaptcha
- Auto-retries on CAPTCHA rejection — the server returns a fresh CAPTCHA + Turnstile on every failure, and the script just keeps going (up to 20 attempts)
- Compares pre/post expiry dates to confirm the renewal actually took
- Multi-account support
- Telegram notifications

## Requirements

- Linux / macOS / Windows
- Python 3.10+ — or just Docker
- A browser GUI environment (Turnstile cannot be solved in true headless mode; the Docker image ships xvfb)

## Configuration

Copy `.env.example` to `.env` and fill it in:

```bash
cp .env.example .env
```

| Variable | Required | Description |
|---|---|---|
| `XSERVER_ACCOUNT` | ✅ | `email:password`. Multiple accounts joined by `&`. |
| `YESCAPTCHA_KEY` | ✅ | YesCaptcha API key, used to solve Turnstile. |
| `CAPTCHA_API_URL` | default | Bundled OCR endpoint, defaults to the community-shared service. |
| `ANTHROPIC_API_KEY` | optional | Used as OCR fallback. Without it, the script fails when the bundled service is unreachable. |
| `ANTHROPIC_MODEL` | optional | Defaults to `claude-opus-4-7`. |
| `ANTHROPIC_BASE_URL` | optional | Set when going through a proxy or reseller. |
| `TELEGRAM_BOT_TOKEN` | optional | Telegram notifications. |
| `TELEGRAM_CHAT_ID` | optional | Telegram chat ID. |

## Install & Run

### Option 1: Run directly (recommended for local testing)

```bash
# 1. Install uv (if needed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Install Python deps + Playwright Chromium
uv sync
uv run playwright install chromium

# 3. Edit .env and run
set -a && source .env && set +a && uv run python xserver-renew.py
```

### Option 2: Docker (recommended for server deployment)

No prebuilt image — build locally with `build .`. The container runs as a long-lived service: it renews once on startup, then once every 24 hours. No host-side cron required.

```bash
# Build and start in the background
docker compose up -d --build

# Tail the renewal output
docker compose logs -f

# Stop
docker compose down
```

Override the cadence (e.g. every 12 hours) by uncommenting the `INTERVAL_SECONDS` block in `compose.yaml`.

To force an extra one-off run without disturbing the schedule:

```bash
docker compose exec xserver-renew xvfb-run -a python xserver-renew.py
```

Notes:
- `compose.yaml` mounts `./sessions` and `./debug`, so login cookies and debug artifacts survive on the host.
- The container uses `xvfb-run` to give Chromium a virtual display, so Turnstile passes.
- Image is based on `mcr.microsoft.com/playwright/python:v1.57.0-noble` (~1.6 GB, includes Chromium).
- The host **does not** need a desktop, X server, or any GUI stack — everything runs inside the container. Tested on bare Debian 13 with only Docker installed.

#### First-run 2FA on a headless server

On first login XServer triggers a "new environment" 2FA challenge. The script pauses up to 5 minutes for you to type the code in the browser window — but on a headless server there is no window. Two ways out:

1. **Run once locally first**, complete the 2FA in the visible Chromium, then `scp -r sessions/ user@server:/path/to/repo/` so the server starts with valid cookies.
2. **Disable new-environment verification** in your XServer account settings.

## How It Works

1. Restore cached cookies and skip login when possible
2. Read the current expiry date from the VPS detail page
3. **`days_left > 1` → exit early** without touching any paid service
4. Open the renewal page → OCR the CAPTCHA → solve Turnstile → submit
5. On `認証コードが正しくありません`, refresh and retry with a new CAPTCHA + Turnstile
6. Re-read the expiry date; only mark success when the new date is strictly later than the old one
7. Push the result to Telegram

## Notes

1. **XServer's free VPS can only be renewed within 1 day of expiry.** Outside that window the renewal link doesn't appear.
2. **`YESCAPTCHA_KEY` is required.** Turnstile cannot be solved automatically inside xvfb without a paid solver service.
3. **First login triggers new-environment 2FA.** The script waits up to 5 minutes for manual completion, then caches cookies. Subsequent runs reuse them.
4. **On a headless server**, either use Docker (xvfb is bundled) or install xvfb on the host and wrap with `xvfb-run`.

## Files

- `xserver-renew.py` — main script
- `pyproject.toml` / `uv.lock` — Python dependencies
- `.env.example` — config template
- `Dockerfile` / `compose.yaml` / `.dockerignore` — Docker deployment
- `sessions/` — login cookies (created at runtime)
- `debug/` — failure screenshots, HTML, CAPTCHA images (created at runtime)

## License

MIT
