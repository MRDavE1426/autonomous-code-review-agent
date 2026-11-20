FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv/app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY main.py .
# Non-root user; /data holds the SQLite checkpoint database (mounted volume).
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data && chown appuser:appuser /data
USER appuser
ENV DATABASE_PATH=/data/reviews.db SANDBOX_MODE=local
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"
# No secrets are baked in: pass them at runtime (env_file / -e).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
