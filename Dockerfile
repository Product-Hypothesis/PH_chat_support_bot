# PH_chat_support_bot（仕様 .plan/09_architecture_ops.md §8・§12）
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 依存は uv.lock の版をそのまま入れる
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY migrations ./migrations

RUN groupadd --gid 1000 bot \
 && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin bot \
 && mkdir -p /app/config /app/data /app/backups /app/manuals \
 && chown bot:bot /app/data /app/backups

ENV PATH="/opt/venv/bin:${PATH}"
USER bot

# exec 形式（シグナルが Python に届くように）
CMD ["python", "-m", "app"]
