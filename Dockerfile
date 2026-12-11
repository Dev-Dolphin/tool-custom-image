FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8686 \
    OUTPUT_DIR=/tmp/imgbatch_outputs \
    ENABLE_SERVER_BROWSE=false \
    ZIP_TTL_SECONDS=3600

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates
COPY static ./static

RUN adduser --disabled-password --gecos "" appuser \
    && mkdir -p /tmp/imgbatch_outputs \
    && chown -R appuser:appuser /app /tmp/imgbatch_outputs

USER appuser

EXPOSE 8686

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8686/health', timeout=3)" || exit 1

# Single gthread worker keeps SSE job state in shared memory while supporting
# concurrent LAN/company users & long-running SSE streams (--timeout 0).
CMD ["gunicorn", "--bind", "0.0.0.0:8686", "--workers", "1", "--worker-class", "gthread", "--threads", "16", "--timeout", "0", "--keep-alive", "5", "--access-logfile", "-", "app:app"]

