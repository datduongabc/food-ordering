# Build stage: resolves and installs the locked dependencies. uv and its download cache stay
# here; the image that runs gets only the finished virtual environment.
FROM python:3.14-slim AS deps

COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
COPY pyproject.toml uv.lock ./
# The cache lives in BuildKit, not in a layer: rebuilds reuse downloads, the image never ships
# them (it carried 107 MB of them before).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# Same base as the build stage, so the venv's interpreter path still exists.
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app
COPY --from=deps /opt/venv /opt/venv

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
# Seeded dish photos. Compose mounts a volume at /app/media so uploads survive rebuilds; a
# volume is filled from the image only when first created, so each start copies across any
# seeded photo it lacks (from a newer menu migration), never overwriting what is there.
COPY media ./seed-media

RUN useradd --system --create-home app && mkdir media && chown -R app:app /app/media
USER app

EXPOSE 8000
# Seeded photos are synced, missing thumbnails made and migrations run on every start; all
# three are no-ops once current.
# The app logs each request itself, with its id, so uvicorn's access log would only repeat it.
# Which proxy may set the client address comes from FORWARDED_ALLOW_IPS (uvicorn reads it;
# default 127.0.0.1), set in docker-compose.yml to the nginx container alone.
CMD ["sh", "-c", "cp -rT --update=none seed-media media && python -m app.cli thumbnails && alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY:-4} --proxy-headers --no-access-log"]
