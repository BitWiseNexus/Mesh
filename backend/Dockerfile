# syntax=docker/dockerfile:1

# The Mesh backend (FastAPI). Built from this folder:
#
#   docker build -t mesh-backend backend
#
# Settings come from the environment (see .env.example). One container is one backend: live
# runs are held in the process, so don't start several workers.

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.23 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Only the dependencies (the lock file decides the versions); the app is plain source, copied below.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project


FROM python:3.12-slim-bookworm
# The Python Code tool starts its sandboxes with the Docker command line. It only works when
# the container is given a Docker daemon to talk to (see docker-compose.sandbox.yml); without
# one, set PYTHON_SANDBOX=off.
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
RUN useradd --system --uid 10001 --create-home mesh
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY app ./app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER mesh
EXPOSE 8000
# PORT: hosts such as Cloud Run say which port to listen on.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
