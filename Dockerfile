# Pinned to match the playwright version in pyproject.toml / uv.lock.
# The image already ships with Chromium and xvfb installed.
FROM mcr.microsoft.com/playwright/python:v1.57.0-noble

# Bring in the uv binary for reproducible dependency installs.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install Python deps in their own layer for fast rebuilds.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

# Copy the script.
COPY xserver-renew.py ./

# These hold per-account cookies and debug artifacts. They are normally
# mounted as volumes from the host so state survives across runs.
RUN mkdir -p /app/sessions /app/debug

# Cloudflare Turnstile cannot be solved in true headless mode, so the
# script always launches Chromium with headless=False. xvfb-run provides
# the virtual X display Chromium needs to run that way inside a container.
CMD ["xvfb-run", "-a", "--server-args=-screen 0 1280x900x24 -ac", \
     "python", "xserver-renew.py"]
