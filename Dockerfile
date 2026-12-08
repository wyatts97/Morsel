FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/cache/huggingface \
    HOST=0.0.0.0 \
    PORT=8787 \
    DB_PATH=/app/data/morsel.db

WORKDIR /app

# Dependencies first so code changes don't reinstall them.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY server ./server
COPY web ./web
# Settings hands out the widget script, filled in for you.
COPY widget ./widget

# Run as an unprivileged user. Named volumes mounted on these folders inherit the ownership.
RUN useradd --create-home --uid 1000 morsel \
    && mkdir -p /app/data /app/cache \
    && chown -R morsel:morsel /app/data /app/cache
USER morsel

EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/ping', timeout=4)"

CMD ["python", "-m", "server"]
