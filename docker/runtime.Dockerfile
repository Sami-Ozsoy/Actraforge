FROM python:3.12.8-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src/ ./src/
COPY lab/ ./lab/
COPY alembic.ini ./
RUN uv sync --locked --no-dev

RUN useradd --create-home actraforge
USER actraforge
