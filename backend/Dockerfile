# syntax=docker/dockerfile:1
# Backend: FastAPI + Claude Code CLI, который backend запускает подпроцессом.
# Контекст сборки — корень репозитория (нужен pyproject.toml).

# Delivery converter is pinned separately: Claude CLI keeps its original Node 20.
FROM node:24.11.1-bookworm-slim AS docx
WORKDIR /opt/coreteams-docx
COPY runner/document-tools/docx/package.json runner/document-tools/docx/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY runner/document-tools/docx/src ./src
COPY runner/document-tools/docx/test ./test
RUN npm test

FROM node:20-bookworm-slim

COPY --from=docx /usr/local/bin/node /opt/coreteams-docx/node
COPY --from=docx /opt/coreteams-docx /opt/coreteams-docx

# 2.1.112 — последняя версия, где CLI — cli.js под Node. С 2.1.113 npm ставит
# нативный бинарник на Bun, а он требует SSE4.2, которого нет у CPU сервера (qemu64).
ARG CLAUDE_CODE_VERSION=2.1.112

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    HOME=/home/node \
    DATABASE_URL=sqlite+aiosqlite:////app/backend/data/history.db \
    WORKSPACE_ROOT=/home/node/.claude-web/workspaces \
    CLAUDE_PERMISSION_MODE=acceptEdits

RUN apt-get update \
    && apt-get install --yes --no-install-recommends python3 python3-venv git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && npm install --global "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"

WORKDIR /app

COPY pyproject.toml ./
COPY backend ./backend
RUN pip install --no-cache-dir .

RUN mkdir -p /app/backend/data /home/node/.claude-web/workspaces /home/node/.claude \
    && chown -R node:node /app /home/node

USER node
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
