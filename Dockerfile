# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS frontend-build

WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    HOME=/tmp \
    BEET_BIN=/opt/venv/bin/beet \
    MLM_ENVIRONMENT=production \
    MLM_DATABASE_PATH=/music/database/catalog.sqlite3 \
    MLM_FRONTEND_DIST_PATH=/app/frontend/build \
    MUSIC_INBOX=/music/inbox \
    MUSIC_LIBRARY=/music/library \
    MUSIC_QUARANTINE=/music/quarantine \
    MUSIC_DATABASE_DIR=/music/database \
    MUSIC_CONFIG_DIR=/config

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ffmpeg libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 mlm \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/mlm --shell /usr/sbin/nologin mlm \
    && python -m venv /opt/venv

WORKDIR /app

COPY pyproject.toml ./
COPY backend ./backend
COPY worker ./worker
COPY alembic.ini ./
COPY deploy/entrypoints/web.sh /usr/local/bin/mlm-web
COPY deploy/entrypoints/worker.sh /usr/local/bin/mlm-worker

RUN /opt/venv/bin/pip install --no-cache-dir ".[worker]" \
    && chmod 0755 /usr/local/bin/mlm-web /usr/local/bin/mlm-worker \
    && mkdir -p /music/inbox /music/library /music/quarantine /music/database /config \
    && chown -R 1000:1000 /config /music

COPY --from=frontend-build /src/frontend/build ./frontend/build

USER 1000:1000
EXPOSE 8000

CMD ["/usr/local/bin/mlm-web"]
