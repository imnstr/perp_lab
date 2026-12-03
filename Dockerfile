FROM python:3.12-slim

WORKDIR /app

# System deps для pyarrow, websockets, aiosqlite
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Код
COPY src/ ./src/
COPY research/ ./research/
COPY scripts/ ./scripts/
COPY config/ ./config/

# Runtime dirs
RUN mkdir -p logs data/history config_history backtest_results \
    research/data/ticks backups db

ENV PYTHONUNBUFFERED=1
ENV TZ=UTC
