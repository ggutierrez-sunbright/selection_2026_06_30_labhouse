FROM python:3.14-slim

# uv binary from the official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# deps first for layer caching
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# alembic config + migrations: the api runs `alembic upgrade head` on startup, so both must be in the image.
COPY alembic.ini ./
COPY alembic ./alembic
RUN uv sync --frozen --no-dev

CMD ["uv", "run", "uvicorn", "attribution_engine.ingest.api:app", "--host", "0.0.0.0", "--port", "9000"]
