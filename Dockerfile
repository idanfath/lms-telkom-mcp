FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
COPY src src
RUN uv sync --locked --no-dev --no-editable --no-cache --no-python-downloads

FROM python:3.13-slim
COPY --from=build /app/.venv /app/.venv
ENV HOME=/home/lms PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER 1000:1000
CMD ["lms-telkom-mcp"]
