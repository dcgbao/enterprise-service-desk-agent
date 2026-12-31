FROM python:3.12.13-slim-bookworm@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

ENV TIKTOKEN_CACHE_DIR=/app/tokenizers

FROM base AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.11.2@sha256:a4b988852921cbd194dcb3dfe7e355a19ecfd77563fb821ad9d2cd6582212055 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache

RUN .venv/bin/python -c "import tiktoken; tiktoken.get_encoding('o200k_base'); tiktoken.encoding_for_model('text-embedding-3-small')"

FROM base AS runtime
COPY --from=dependencies /app/tokenizers /app/tokenizers
ENV PATH="/app/.venv/bin:${PATH}"
RUN useradd --no-create-home --user-group --uid 10001 app
COPY --from=dependencies /app/.venv /app/.venv
COPY backend/app ./app
COPY backend/migrations ./migrations
COPY data/knowledge ./data/knowledge
COPY backend/aws-rds-seoul-ca.crt /etc/ssl/certs/aws-rds.pem
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=2 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/api/health/live', timeout=3).close()"]
CMD ["/app/.venv/bin/uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
