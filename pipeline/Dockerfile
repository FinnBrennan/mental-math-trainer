FROM python:3.12-slim

WORKDIR /app

RUN pip install uv

COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN uv sync --no-dev --frozen

ENV DUCKDB_PATH=/data/mental_math.duckdb

CMD [".venv/bin/python", "-m", "mental_math.ingest"]
