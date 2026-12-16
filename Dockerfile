FROM python:3.12-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    libffi-dev \
    libsqlcipher-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt \
    && pip install --no-cache-dir --prefix=/install sqlcipher3

FROM python:3.12-slim

WORKDIR /app

# Только рантайм-библиотека SQLCipher, без компиляторов и заголовков.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libsqlcipher1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local

COPY src/ ./src/
COPY run.py .

RUN groupadd -g 1000 seednox && useradd -u 1000 -g seednox -s /bin/sh appuser \
    && mkdir -p /app/data && chown -R appuser:seednox /app

USER appuser

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV DATABASE_PATH=/app/data/seednox.db

CMD ["python", "run.py"]
