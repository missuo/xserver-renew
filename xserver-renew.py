#!/usr/bin/env python3
"""XServer free VPS auto-renewal.

Logs into the XServer control panel, checks the free VPS expiry date, and
renews automatically when the renewal window opens (XServer accepts renewal
only within ~1 day of expiry). Solves the Japanese hiragana CAPTCHA via a
bundled OCR service (with an optional Anthropic Claude vision fallback) and
the Cloudflare Turnstile widget via YesCaptcha.

Environment variables:
    XSERVER_ACCOUNT       Required. ``email:password``. Multiple accounts
                          separated by ``&``.
    YESCAPTCHA_KEY        Required. YesCaptcha API key for Turnstile.
    CAPTCHA_API_URL       Optional. Bundled CAPTCHA OCR endpoint.
    ANTHROPIC_API_KEY     Optional. Used as fallback when the bundled OCR
                          service is unreachable.
    ANTHROPIC_MODEL       Optional. Defaults to ``claude-opus-4-7``.
    ANTHROPIC_BASE_URL    Optional. Read by the SDK automatically.
    TELEGRAM_BOT_TOKEN    Optional. Telegram notifications.
    TELEGRAM_CHAT_ID      Optional. Telegram chat ID.

Note: Cloudflare Turnstile cannot be solved in true headless mode, so the
script always launches Chromium with ``headless=False``. When deploying
inside a container, wrap the entrypoint with ``xvfb-run``.
"""

import asyncio
import base64
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import anthropic
import requests
from playwright.async_api import Page, async_playwright

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ACCOUNTS_RAW = os.environ.get("XSERVER_ACCOUNT", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

CAPTCHA_API_URL = os.environ.get(
    "CAPTCHA_API_URL",
    "https://captcha-120546510085.asia-northeast1.run.app",
)
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-7")
YESCAPTCHA_KEY = os.environ.get("YESCAPTCHA_KEY", "")

# XServer endpoints.
LOGIN_URL = "https://secure.xserver.ne.jp/xapanel/login/xserver/"
VPS_INDEX_URL = "https://secure.xserver.ne.jp/xapanel/xvps/index"

# Hard-coded site key for XServer's Turnstile widget.
TURNSTILE_SITEKEY = "0x4AAAAAABlb1fIlWBrSDU3B"

# Local persistence directories (created on demand).
SESSION_DIR = Path(__file__).parent / "sessions"
DEBUG_DIR = Path(__file__).parent / "debug"

# JST — XServer dates and the renewal window are JST.
JST = timezone(timedelta(hours=9))

# Safety cap on the CAPTCHA + Turnstile + submit retry loop.
MAX_CAPTCHA_RETRIES = 20

# Lazily-initialized Anthropic client (only constructed if fallback is used).
_anthropic_client: Optional[anthropic.Anthropic] = None


def _get_anthropic_client() -> anthropic.Anthropic:
    """Return a process-wide singleton Anthropic client."""
    global _anthropic_client
    if _anthropic_client is None:
        _anthropic_client = anthropic.Anthropic()
    return _anthropic_client


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class Logger:
    """Tiny stdout logger with timestamps and status icons."""

    _ICONS = {"OK": "✓", "WARN": "⚠", "WAIT": "⏳", "INFO": "ℹ"}

    @staticmethod
    def log(tag: str, msg: str, icon: str = "INFO") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        glyph = Logger._ICONS.get(icon, icon)
        print(f"[{ts}] [{tag}] {glyph} {msg}")


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def parse_accounts(raw: str) -> list[dict[str, str]]:
    """Parse ``email1:pass1&email2:pass2`` into a list of dicts."""
    accounts: list[dict[str, str]] = []
    for item in (raw or "").split("&"):
        item = item.strip()
        if ":" in item:
            email, password = item.split(":", 1)
            accounts.append({"email": email.strip(), "password": password.strip()})
    return accounts


def parse_jp_date(s: str) -> Optional[date]:
    """Parse a Japanese-style date (e.g. ``2026年5月12日``) into a ``date``."""
    if not s:
        return None
    m = re.search(
        r"(\d{4})\s*[年/\-]\s*(\d{1,2})\s*[月/\-]\s*(\d{1,2})\s*日?",
        s.strip(),
    )
    if not m:
        return None
    try:
        return date(*map(int, m.groups()))
    except ValueError:
        return None


def send_telegram(message: str) -> None:
    """Send a notification via Telegram (no-op if not configured)."""
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception:
        # Notifications are best-effort; never let them break the run.
        pass


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------

CAPTCHA_PROMPT = (
    "You are reading a Japanese CAPTCHA. The image contains EXACTLY 6 digits "
    "spelled out in hiragana, left to right. Diagonal lines and scribbles are "
    "noise — IGNORE them. Read only the hiragana characters underneath.\n\n"
    "Hiragana → digit mapping (a digit may be one OR two hiragana):\n"
    "  ぜろ / まる = 0\n"
    "  いち = 1\n"
    "  に = 2\n"
    "  さん = 3\n"
    "  よん / し = 4\n"
    "  ご = 5\n"
    "  ろく = 6\n"
    "  なな / しち = 7\n"
    "  はち = 8\n"
    "  きゅう / く = 9\n\n"
    "Method:\n"
    "1. Mentally erase every straight diagonal stroke (those are decoy lines).\n"
    "2. Segment the remaining hiragana into 6 groups, left to right.\n"
    "3. Each group is one of the readings above — map it to its digit.\n"
    "4. Watch for visually similar pairs that change the answer:\n"
    "   は vs ほ, ち vs さ, く vs し, ろ vs る, ぬ vs め.\n\n"
    "Output rules:\n"
    "- Output EXACTLY 6 digits.\n"
    "- No spaces, no punctuation, no explanation, no markdown.\n"
    "- If a group is ambiguous, pick the most likely digit; never output fewer than 6."
)


def _ocr_bundled(img_data_url: str) -> tuple[str, Optional[str]]:
    """Call the bundled XServer-trained OCR service once.

    Returns one of:
        ``("ok", "123456")``      — success, exactly 6 digits.
        ``("bad_result", None)``  — HTTP 200 but the response is not 6 digits.
                                    The image is genuinely hard; the caller
                                    should refresh and retry the bundled
                                    service rather than fall back.
        ``("unavailable", None)`` — HTTP 5xx, network error, or timeout.
                                    The service itself is down; caller should
                                    fall back to Anthropic.
    """
    payload = (
        img_data_url
        if img_data_url.startswith("data:")
        else f"data:image/png;base64,{img_data_url}"
    )
    try:
        r = requests.post(
            CAPTCHA_API_URL,
            data=payload,
            headers={"Content-Type": "text/plain"},
            timeout=20,
        )
    except (requests.Timeout, requests.ConnectionError) as e:
        Logger.log("OCR", f"Bundled API network error: {e}", "WARN")
        return ("unavailable", None)
    except Exception as e:
        Logger.log("OCR", f"Bundled API exception: {e}", "WARN")
        return ("unavailable", None)

    if r.status_code >= 500:
        Logger.log("OCR", f"Bundled API HTTP {r.status_code}", "WARN")
        return ("unavailable", None)
    if r.status_code != 200:
        Logger.log("OCR", f"Bundled API HTTP {r.status_code}: {r.text[:120]}", "WARN")
        return ("bad_result", None)

    text = r.text.strip()
    digits = re.sub(r"\D", "", text)
    if len(digits) == 6:
        Logger.log("OCR", f"Bundled API result: {digits}", "OK")
        return ("ok", digits)
    Logger.log("OCR", f"Bundled API returned non-6-digit string: {text!r}", "WARN")
    return ("bad_result", None)


def _ocr_anthropic(img_data_url: str, max_retries: int = 3) -> Optional[str]:
    """Fallback: solve the CAPTCHA with Claude vision."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        Logger.log("OCR", "ANTHROPIC_API_KEY not set; cannot fall back", "WARN")
        return None

    base64_data = (
        img_data_url.split(",", 1)[1]
        if img_data_url.startswith("data:") and "," in img_data_url
        else img_data_url
    )

    try:
        client = _get_anthropic_client()
    except Exception as e:
        Logger.log("OCR", f"Anthropic client init failed: {e}", "WARN")
        return None

    for attempt in range(1, max_retries + 1):
        try:
            Logger.log("OCR", f"Calling {ANTHROPIC_MODEL} (attempt {attempt})…", "WAIT")
            response = client.messages.create(
                model=ANTHROPIC_MODEL,
                max_tokens=8192,
                thinking={"type": "adaptive"},
                output_config={"effort": "high"},
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": base64_data,
                                },
                            },
                            {"type": "text", "text": CAPTCHA_PROMPT},
                        ],
                    }
                ],
            )
            content = next((b.text for b in response.content if b.type == "text"), "")
            digits = re.sub(r"\D", "", content or "")
            if len(digits) == 6:
                Logger.log("OCR", f"Anthropic result: {digits} (raw: {content!r})", "OK")
                return digits
            Logger.log(
                "OCR",
                f"Anthropic result not 6 digits ({len(digits)}): {content!r}",
                "WARN",
            )
        except anthropic.APIStatusError as e:
            Logger.log("OCR", f"Anthropic API error {e.status_code}: {str(e)[:200]}", "WARN")
        except anthropic.APIConnectionError as e:
            Logger.log("OCR", f"Anthropic network error: {e}", "WARN")
        except Exception as e:
            Logger.log("OCR", f"Anthropic attempt {attempt} failed: {e}", "WARN")

    Logger.log("OCR", f"Anthropic OCR failed after {max_retries} attempts", "WARN")
    return None


def ocr_captcha(img_data_url: Optional[str], max_retries: int = 3) -> Optional[str]:
    """Solve the XServer hiragana CAPTCHA (6 digits).

    Tries the bundled OCR service first (free and trained for this specific
    CAPTCHA style). Falls back to Anthropic Claude vision *only* when the
    bundled service is unreachable (HTTP 5xx, network error, or timeout).
    A bundled HTTP 200 with an invalid result returns ``None`` so the
    caller can refresh the page and retry the bundled service with a new
    image — single-image difficulty shouldn't trigger a paid fallback.
    """
    if not img_data_url:
        Logger.log("OCR", "No CAPTCHA image", "WARN")
        return None

    Logger.log("OCR", "Calling bundled OCR API…", "WAIT")
    status, result = _ocr_bundled(img_data_url)
    if status == "ok":
        return result
    if status == "bad_result":
        return None

    Logger.log("OCR", "Bundled API unavailable, falling back to Anthropic", "WARN")
    return _ocr_anthropic(img_data_url, max_retries)


# ---------------------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------------------


async def extract_expire_text(page: Page) -> str:
    """Pull the 'expiry' label/value text from the VPS detail page."""
    js = r"""
    () => {
      const keywords = ["有効期限", "期限"];
      const textOf = (el) => (el && el.innerText ? el.innerText.trim() : "");

      // Try table rows first.
      for (const tr of document.querySelectorAll("tr")) {
        const t = textOf(tr);
        if (keywords.some(k => t.includes(k))) {
          const td = tr.querySelector("td");
          if (td) return textOf(td);
        }
      }
      // Then dt/dd pairs.
      for (const dt of document.querySelectorAll("dt")) {
        if (keywords.some(k => textOf(dt).includes(k))) {
          const dd = dt.nextElementSibling;
          if (dd) return textOf(dd);
        }
      }
      // Fallback: full body text.
      return document.body.innerText || "";
    }
    """
    return await page.evaluate(js)


async def get_expire_date(page: Page) -> Optional[date]:
    """Extract and parse the VPS expiry date from the current page."""
    text = await extract_expire_text(page)
    patterns = [
        r"有効期限[:: ]*\s*([0-9]{4}[年/\-][0-9]{1,2}[月/\-][0-9]{1,2}日?)",
        r"期限[:: ]*\s*([0-9]{4}[年/\-][0-9]{1,2}[月/\-][0-9]{1,2}日?)",
        r"([0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)\s*まで",
        r"([0-9]{4}[/-][0-9]{1,2}[/-][0-9]{1,2})",
    ]
    for p in patterns:
        m = re.search(p, text)
        if m:
            return parse_jp_date(m.group(1))
    return parse_jp_date(text)


async def save_debug_info(page: Page, email: str, stage: str) -> None:
    """Dump a screenshot + HTML snapshot of the current page to ``debug/``."""
    DEBUG_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = f"{email}_{stage}_{ts}"
    try:
        await page.screenshot(path=DEBUG_DIR / f"{prefix}.png")
        html = await page.content()
        (DEBUG_DIR / f"{prefix}.html").write_text(html, encoding="utf-8")
        Logger.log("Debug", f"Saved: {prefix}", "INFO")
    except Exception as e:
        Logger.log("Debug", f"Save failed: {e}", "WARN")


async def cdp_click(cdp, x: int, y: int) -> None:
    """Send a real mouse click via the Chrome DevTools Protocol.

    Used to bypass Playwright's iframe boundary when clicking the
    Cloudflare Turnstile checkbox.
    """
    await cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
    )
    await asyncio.sleep(0.05)
    await cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
    )


async def get_captcha_image_base64(page: Page) -> Optional[str]:
    """Locate the CAPTCHA image and return its data URL (or ``None``)."""
    js = r"""
    () => {
        const selectors = [
            'img[src^="data:image"]',
            'img[style*="border"]',
            'img[src*="captcha"]',
        ];
        for (const sel of selectors) {
            const img = document.querySelector(sel);
            if (img && img.src && img.src.startsWith('data:image')) {
                return img.src;
            }
        }
        for (const img of document.querySelectorAll('img')) {
            if (img.src && img.src.startsWith('data:image')) {
                return img.src;
            }
        }
        return null;
    }
    """
    return await page.evaluate(js)


async def fill_captcha(page: Page, code: str) -> bool:
    """Type the solved CAPTCHA code into the page's input field."""
    if not code:
        return False
    selectors = [
        'input[name*="captcha"]',
        'input[id*="captcha"]',
        'input[placeholder*="数字"]',
        'input[placeholder*="入力"]',
        'input[placeholder*="認証"]',
        'input[type="text"][class*="captcha"]',
        'input[type="text"]',
    ]
    for sel in selectors:
        try:
            locator = page.locator(sel).first
            if await locator.count() == 0:
                continue
            await locator.fill(code)
            await asyncio.sleep(0.5)
            if await locator.input_value() == code:
                Logger.log("CAPTCHA", f"Filled: {code} (via {sel})", "OK")
                return True
        except Exception:
            continue
    Logger.log("CAPTCHA", "No input field found", "WARN")
    return False


# ---------------------------------------------------------------------------
# Cloudflare Turnstile
# ---------------------------------------------------------------------------


def solve_turnstile_yescaptcha(url: str) -> Optional[str]:
    """Solve a Turnstile challenge via the YesCaptcha service."""
    if not YESCAPTCHA_KEY:
        Logger.log("Turnstile", "YESCAPTCHA_KEY not configured", "WARN")
        return None

    Logger.log("Turnstile", "Submitting task to YesCaptcha…", "WAIT")
    try:
        r = requests.post(
            "https://api.yescaptcha.com/createTask",
            json={
                "clientKey": YESCAPTCHA_KEY,
                "task": {
                    "type": "TurnstileTaskProxyless",
                    "websiteURL": url,
                    "websiteKey": TURNSTILE_SITEKEY,
                },
            },
            timeout=30,
        )
        data = r.json()
        if data.get("errorId"):
            Logger.log("Turnstile", f"createTask failed: {data.get('errorDescription')}", "WARN")
            return None

        task_id = data.get("taskId")
        Logger.log("Turnstile", f"Task ID: {task_id}", "INFO")

        # Poll for the result. YesCaptcha typically returns within ~30s.
        for i in range(60):
            time.sleep(3)
            r = requests.post(
                "https://api.yescaptcha.com/getTaskResult",
                json={"clientKey": YESCAPTCHA_KEY, "taskId": task_id},
                timeout=30,
            )
            data = r.json()
            if data.get("status") == "ready":
                token = data["solution"]["token"]
                Logger.log("Turnstile", f"Solved (token len {len(token)})", "OK")
                return token
            if data.get("errorId"):
                Logger.log("Turnstile", f"YesCaptcha error: {data.get('errorDescription')}", "WARN")
                return None
            if i % 5 == 0:
                Logger.log("Turnstile", f"Waiting… ({i*3}s)", "WAIT")

        Logger.log("Turnstile", "YesCaptcha polling timed out", "WARN")
        return None
    except Exception as e:
        Logger.log("Turnstile", f"YesCaptcha error: {e}", "WARN")
        return None


async def inject_turnstile_token(page: Page, token: str) -> dict:
    """Inject a Turnstile token into the page and trigger callbacks."""
    js = f"""
    () => {{
        const result = {{ found: false, callbackCalled: false, valueLen: 0 }};

        const selectors = [
            'input[name="cf-turnstile-response"]',
            'textarea[name="cf-turnstile-response"]',
            'input[id*="turnstile"][id*="response"]',
        ];
        for (const sel of selectors) {{
            for (const el of document.querySelectorAll(sel)) {{
                el.value = "{token}";
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                result.found = true;
            }}
        }}

        // XServer's site exposes a global `callbackTurnstile` hook.
        if (typeof window.callbackTurnstile === 'function') {{
            try {{
                window.callbackTurnstile("{token}");
                result.callbackCalled = true;
            }} catch (e) {{}}
        }}
        const widget = document.querySelector('.cf-turnstile');
        if (widget) {{
            const cbName = widget.getAttribute('data-callback');
            if (cbName && cbName !== 'callbackTurnstile' && typeof window[cbName] === 'function') {{
                try {{ window[cbName]("{token}"); result.callbackCalled = true; }} catch (e) {{}}
            }}
        }}

        // Force-enable the submit button if the page kept it disabled.
        for (const btn of document.querySelectorAll('input[type="submit"], button[type="submit"]')) {{
            btn.disabled = false;
        }}

        const responseEl = document.querySelector('input[name="cf-turnstile-response"]');
        result.valueLen = responseEl ? responseEl.value.length : 0;
        return result;
    }}
    """
    return await page.evaluate(js)


async def check_turnstile_status(page: Page) -> dict:
    """Inspect the Turnstile widget state on the current page."""
    js = """
    () => {
        const hasTurnstile = !!document.querySelector('.cf-turnstile');
        const responseInput = document.querySelector(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
        );
        const responseLen = responseInput ? responseInput.value.length : 0;

        let submitBtn = document.querySelector('input[type="submit"], button[type="submit"]');
        if (!submitBtn) {
            submitBtn = Array.from(document.querySelectorAll('button'))
                .find(b => b.innerText.includes('継続') || b.innerText.includes('確認'));
        }
        const submitDisabled = submitBtn ? submitBtn.disabled : null;
        return { hasTurnstile, responseLen, submitDisabled };
    }
    """
    return await page.evaluate(js)


async def handle_turnstile(page: Page, cdp, max_wait: int = 30) -> bool:
    """Solve the Turnstile widget on the current page.

    Strategy (in order):
      1. Wait briefly to see if it self-resolves.
      2. Click the checkbox via raw CDP mouse events (real-mouse trick).
      3. Fall back to YesCaptcha and inject the returned token.
    """
    Logger.log("Turnstile", "Checking widget state…", "WAIT")
    status = await check_turnstile_status(page)
    Logger.log(
        "Turnstile",
        f"present={status.get('hasTurnstile')} "
        f"response_len={status.get('responseLen')} "
        f"btn_disabled={status.get('submitDisabled')}",
        "INFO",
    )

    if status.get("responseLen", 0) > 10 and not status.get("submitDisabled"):
        Logger.log("Turnstile", "Already solved", "OK")
        return True
    if not status.get("hasTurnstile"):
        Logger.log("Turnstile", "No widget on page", "INFO")
        return True

    # Stage 1: passive wait for auto-pass.
    Logger.log("Turnstile", "Waiting for auto-pass…", "WAIT")
    for _ in range(10):
        await asyncio.sleep(1)
        status = await check_turnstile_status(page)
        if status.get("responseLen", 0) > 10 and not status.get("submitDisabled"):
            Logger.log("Turnstile", "Auto-passed", "OK")
            return True

    # Stage 2: CDP click on the checkbox area.
    box = await page.evaluate(
        """() => {
            const el = document.querySelector('.cf-turnstile');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return { x: r.x, y: r.y, width: r.width, height: r.height };
        }"""
    )
    if box:
        x = int(box["x"] + 30)
        y = int(box["y"] + box["height"] / 2)
        Logger.log("Turnstile", f"CDP click ({x}, {y})", "INFO")
        await cdp_click(cdp, x, y)
        for i in range(max_wait):
            await asyncio.sleep(1)
            status = await check_turnstile_status(page)
            if status.get("responseLen", 0) > 10 and not status.get("submitDisabled"):
                Logger.log("Turnstile", "CDP click solved it", "OK")
                return True
            if i % 5 == 0:
                Logger.log("Turnstile", f"Waiting after click… ({i}s)", "WAIT")

    # Stage 3: YesCaptcha fallback.
    Logger.log("Turnstile", "CDP click ineffective, using YesCaptcha", "INFO")
    token = solve_turnstile_yescaptcha(page.url)
    if not token:
        return False

    result = await inject_turnstile_token(page, token)
    Logger.log("Turnstile", f"Token injection: {result}", "INFO")
    if not result.get("found"):
        Logger.log("Turnstile", "No response field to inject into", "WARN")
        return False

    for _ in range(10):
        await asyncio.sleep(1)
        status = await check_turnstile_status(page)
        if status.get("responseLen", 0) > 10 and not status.get("submitDisabled"):
            Logger.log("Turnstile", "Token accepted, button enabled", "OK")
            return True

    if status.get("responseLen", 0) > 10:
        # The DOM has the token but the page kept the button disabled —
        # try to submit anyway; XServer often accepts it.
        Logger.log(
            "Turnstile",
            "Token in DOM but button still disabled — proceeding anyway",
            "WARN",
        )
        return True
    return False


# ---------------------------------------------------------------------------
# Renewal-flow internals
# ---------------------------------------------------------------------------


def _save_captcha_image(data_url: str, email: str, attempt: int) -> None:
    """Persist the raw CAPTCHA image to ``debug/`` for later inspection."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = DEBUG_DIR / f"{email}_captcha_{ts}_a{attempt}.png"
        out.write_bytes(base64.b64decode(b64))
        Logger.log("CAPTCHA", f"Image saved: {out.name}", "INFO")
    except Exception as e:
        Logger.log("CAPTCHA", f"Image save failed: {e}", "WARN")


async def _safe_reload(page: Page) -> None:
    """Reload the page, swallowing transient navigation errors."""
    try:
        await page.reload()
        await asyncio.sleep(3)
    except Exception:
        pass


async def _click_submit(page: Page) -> None:
    """Click the renewal-confirm submit button (with a forced fallback)."""
    selectors = [
        'input[type="submit"]:not([disabled])',
        'button[type="submit"]:not([disabled])',
    ]
    for sel in selectors:
        try:
            btn = await page.query_selector(sel)
            if not btn:
                continue
            label = (
                await btn.inner_text()
                if await btn.evaluate("el => el.tagName") == "BUTTON"
                else await btn.get_attribute("value")
            )
            Logger.log("Renewal", f"Clicking submit: {label}", "INFO")
            await btn.click()
            return
        except Exception as e:
            Logger.log("Renewal", f"Click failed ({sel}): {e}", "WARN")

    # Fall back to a forced click.
    try:
        await page.click('input[type="submit"], button[type="submit"]', force=True)
        Logger.log("Renewal", "Force-clicked submit", "OK")
    except Exception as e:
        Logger.log("Renewal", f"Force-click failed: {e}", "WARN")


# ---------------------------------------------------------------------------
# Renewal flow
# ---------------------------------------------------------------------------


async def renew_account(playwright, email: str, password: str) -> dict[str, Any]:
    """Run the full login → check expiry → renew flow for one account."""
    Logger.log("Account", f"Processing {email}", "WAIT")

    result: dict[str, Any] = {
        "email": email,
        "success": False,
        "msg": "",
        "old_expire": None,
        "new_expire": None,
        "captcha_attempts": 0,
    }

    browser = None
    try:
        browser = await playwright.chromium.launch(
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        )
        page = await context.new_page()
        cdp = await context.new_cdp_session(page)

        # --- Restore cached session if available ---
        SESSION_DIR.mkdir(exist_ok=True)
        session_file = SESSION_DIR / f"{email}.json"
        if session_file.exists():
            try:
                with open(session_file) as f:
                    await context.add_cookies(json.load(f))
                Logger.log("Session", "Loaded cached cookies", "OK")
            except Exception:
                pass

        # --- Login (skipped if cookies are still valid) ---
        await page.goto(LOGIN_URL, timeout=60000)
        await asyncio.sleep(3)

        if "login" in page.url:
            Logger.log("Login", "Submitting credentials…", "INFO")
            await page.fill("#memberid", email)
            await page.fill("#user_password", password)
            await asyncio.sleep(1)
            await page.click('input[name="action_user_login"]')
            await asyncio.sleep(5)

            # New-environment 2FA challenge — pause for the user to complete
            # it manually in the visible browser window. Subsequent runs
            # reuse the saved cookies and skip 2FA entirely.
            page_text = await page.evaluate("() => document.body.innerText")
            if "新しい環境からのログイン" in page_text or "認証コード" in page_text:
                Logger.log("2FA", "New-environment verification detected (5 min wait)", "WAIT")
                Logger.log("2FA", "Complete the email/SMS code in the browser window", "INFO")
                for i in range(60):  # 60 × 5s = 5 minutes
                    await asyncio.sleep(5)
                    if "login" not in page.url:
                        Logger.log("2FA", "Verification cleared", "OK")
                        break
                    if i % 6 == 0:
                        Logger.log("2FA", f"Still waiting… ({i*5}s)", "WAIT")

            if "login" in page.url:
                await save_debug_info(page, email, "login_failed")
                result["msg"] = "Login failed"
                return result

            cookies = await context.cookies()
            with open(session_file, "w") as f:
                json.dump(cookies, f)
            Logger.log("Login", "Success — cookies saved", "OK")

        # --- Locate the VPS detail page ---
        await page.goto(VPS_INDEX_URL, timeout=60000)
        await asyncio.sleep(3)

        detail_href = await page.evaluate(
            "document.querySelector('a[href*=\"server/detail\"]')?.getAttribute('href')"
        )
        if not detail_href:
            await save_debug_info(page, email, "no_vps")
            result["msg"] = "No VPS found on account"
            return result

        detail_url = f"https://secure.xserver.ne.jp{detail_href}"
        await page.goto(detail_url, timeout=60000)
        await asyncio.sleep(2)

        old_expire = await get_expire_date(page)
        if old_expire:
            Logger.log("Expiry", f"Current expiry: {old_expire}", "INFO")
            result["old_expire"] = old_expire

            # XServer accepts renewal only within ~1 day of expiry. Bail
            # early to avoid spending OCR / Turnstile budget on a request
            # the server would refuse anyway.
            jst_today = datetime.now(JST).date()
            days_left = (old_expire - jst_today).days
            Logger.log("Expiry", f"{days_left} days left (JST today: {jst_today})", "INFO")
            if days_left > 1:
                result["msg"] = f"{days_left} days left — outside renewal window (≤1 day)"
                Logger.log("Renewal", result["msg"], "INFO")
                result["success"] = True  # not a failure, just not yet
                return result
            if days_left < 0:
                Logger.log(
                    "Expiry",
                    f"Already expired by {-days_left} days, attempting anyway",
                    "WARN",
                )
        else:
            Logger.log("Expiry", "Could not parse current expiry date", "WARN")
            await save_debug_info(page, email, "no_old_expire")

        # --- Find the renewal entry point ---
        extend_href = await page.evaluate(
            "document.querySelector('a[href*=\"extend\"]')?.getAttribute('href')"
        )
        if not extend_href:
            result["msg"] = "Renewal link not found (probably outside renewal window)"
            return result
        Logger.log("Renewal", "Renewal link found", "OK")

        await page.goto(f"https://secure.xserver.ne.jp{extend_href}", timeout=60000)
        await asyncio.sleep(3)

        # Click the intro "continue using free VPS" button if shown.
        intro_btn = await page.query_selector(
            'button:has-text("無料VPS"), a:has-text("無料VPS")'
        )
        if intro_btn:
            await intro_btn.click()
            Logger.log("Renewal", "Clicked 'continue using free VPS'", "OK")
            await asyncio.sleep(3)

        # --- CAPTCHA + Turnstile + submit retry loop ---
        # The CAPTCHA is heavily decorated with strikethrough lines so
        # single-shot OCR has imperfect accuracy. On submission failure
        # the server returns the same page with a fresh CAPTCHA, so the
        # loop just keeps going until success or the safety cap.
        captcha_error_text = "認証コードが正しくありません"
        loop_start = time.monotonic()
        submitted_ok = False

        for attempt in range(1, MAX_CAPTCHA_RETRIES + 1):
            result["captcha_attempts"] = attempt
            Logger.log("Attempt", f"=== {attempt}/{MAX_CAPTCHA_RETRIES} ===", "WAIT")

            # 1) Solve the image CAPTCHA.
            captcha_b64 = await get_captcha_image_base64(page)
            if captcha_b64:
                _save_captcha_image(captcha_b64, email, attempt)
                code = ocr_captcha(captcha_b64)
                if not code:
                    Logger.log("CAPTCHA", "OCR failed; reloading for a new image", "WARN")
                    await _safe_reload(page)
                    continue
                if not await fill_captcha(page, code):
                    Logger.log("CAPTCHA", "Fill failed; reloading", "WARN")
                    await _safe_reload(page)
                    continue
            else:
                Logger.log("CAPTCHA", "No CAPTCHA on this page", "INFO")

            # 2) Solve Turnstile (its token is single-use, so it must be
            # re-solved on each retry).
            if not await handle_turnstile(page, cdp):
                Logger.log("Turnstile", "Failed; reloading for next attempt", "WARN")
                await save_debug_info(page, email, f"turnstile_failed_a{attempt}")
                await _safe_reload(page)
                continue

            await asyncio.sleep(2)
            await save_debug_info(page, email, f"before_submit_a{attempt}")

            # 3) Click the submit button.
            await _click_submit(page)
            await asyncio.sleep(3)

            # 4) Check the result.
            page_text = await page.evaluate("() => document.body.innerText")
            await save_debug_info(page, email, f"after_submit_a{attempt}")

            if captcha_error_text in page_text:
                Logger.log("Attempt", f"✗ Attempt {attempt}: wrong CAPTCHA, retrying", "WARN")
                await asyncio.sleep(2)
                continue
            if "エラー" in page_text or "失敗" in page_text:
                Logger.log("Renewal", "Page reports an error (non-CAPTCHA), aborting", "WARN")
                break

            elapsed = time.monotonic() - loop_start
            Logger.log("Attempt", f"✓ Attempt {attempt} cleared CAPTCHA in {elapsed:.0f}s", "OK")
            submitted_ok = True
            break

        if not submitted_ok:
            result["msg"] = (
                f"Failed after {result.get('captcha_attempts', 0)} CAPTCHA retries"
            )
            await save_debug_info(page, email, "all_retries_failed")

        await asyncio.sleep(2)

        # --- Verify the new expiry ---
        await page.goto(detail_url, timeout=60000)
        await asyncio.sleep(3)

        new_expire = await get_expire_date(page)
        if new_expire:
            Logger.log("Expiry", f"New expiry: {new_expire}", "INFO")
            result["new_expire"] = new_expire
        else:
            Logger.log("Expiry", "Could not parse new expiry date", "WARN")
            await save_debug_info(page, email, "no_new_expire")

        if old_expire and new_expire:
            if new_expire > old_expire:
                result["success"] = True
                result["msg"] = f"Renewed: {old_expire} → {new_expire}"
                Logger.log("Renewal", f"✓ {result['msg']}", "OK")
            else:
                result["msg"] = f"Renewal had no effect: {old_expire} == {new_expire}"
                Logger.log("Renewal", result["msg"], "WARN")
                await save_debug_info(page, email, "renew_not_effective")
        elif new_expire:
            result["msg"] = f"Status unknown (new: {new_expire}, no comparison possible)"
            Logger.log("Renewal", result["msg"], "WARN")
        else:
            result["msg"] = "Cannot read expiry date — status unknown"
            Logger.log("Renewal", result["msg"], "WARN")
            await save_debug_info(page, email, "unknown_status")

    except Exception as e:
        result["msg"] = f"Error: {str(e)[:120]}"
        Logger.log("Error", result["msg"], "WARN")
    finally:
        if browser:
            await browser.close()

    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def main() -> None:
    print("=" * 50)
    print("XServer VPS auto-renewal")
    print("=" * 50)

    accounts = parse_accounts(ACCOUNTS_RAW)
    if not accounts:
        print("Error: XSERVER_ACCOUNT is not set")
        print("Format: email:password (or email1:pass1&email2:pass2)")
        return

    Logger.log("Config", f"{len(accounts)} account(s) configured", "INFO")
    if YESCAPTCHA_KEY:
        Logger.log("Config", "YesCaptcha configured", "OK")
    else:
        Logger.log("Config", "YESCAPTCHA_KEY missing — Turnstile fallback may fail", "WARN")

    results: list[dict[str, Any]] = []
    async with async_playwright() as playwright:
        for acc in accounts:
            results.append(await renew_account(playwright, acc["email"], acc["password"]))
            await asyncio.sleep(3)

    success = sum(1 for r in results if r["success"])
    print("=" * 50)
    Logger.log("Summary", f"Success: {success}, Failed: {len(results) - success}", "INFO")

    lines = ["🖥 XServer VPS renewal", ""]
    for r in results:
        icon = "✅" if r["success"] else "❌"
        attempts = r.get("captcha_attempts", 0)
        suffix = f" [CAPTCHA attempts: {attempts}]" if attempts else ""
        lines.append(f"{icon} {r['email']}: {r['msg']}{suffix}")

    msg = "\n".join(lines)
    print(msg)
    send_telegram(msg)


if __name__ == "__main__":
    asyncio.run(main())
