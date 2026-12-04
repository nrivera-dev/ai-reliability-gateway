FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml README.md ./
COPY src ./src
COPY scripts ./scripts
COPY data/evals ./data/evals

RUN uv sync --no-dev

EXPOSE 8000

CMD ["uvicorn", "ai_gateway.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
