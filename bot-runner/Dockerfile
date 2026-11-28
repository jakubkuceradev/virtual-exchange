FROM python:3.15.2-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --no-cache

FROM python:3.15.2-slim AS runtime
LABEL org.opencontainers.image.source="https://github.com/jakubkuceradev/virtual-exchange"
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ENGINE_HEARTBEAT_FILE=/tmp/bot-runner.alive
WORKDIR /app
RUN useradd --create-home --uid 10001 app
COPY --from=builder /app/.venv /app/.venv
USER app
# No configuration in the image: EXCHANGE_URL, REDIS_URL, REDIS_PASSWORD_FILE,
# BOT_TOKENS_DIR and ENGINE_ID come from the deployment.
# Healthy while the engine's event loop keeps touching its heartbeat file.
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, sys, time; sys.exit(time.time() - os.path.getmtime(os.environ['ENGINE_HEARTBEAT_FILE']) > 30)"]
CMD ["bot-runner", "engine"]
