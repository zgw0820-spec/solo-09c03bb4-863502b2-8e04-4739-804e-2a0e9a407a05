FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SYS_DISK_DIR=/data/system-disk \
    LOG_VOLUME_DIR=/data/log-volume

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY repair ./repair
COPY wsgi.py ./

RUN mkdir -p /data/system-disk /data/log-volume

EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"

# The demo writes into bind-mounted directories that Docker creates as root,
# so the container runs as root to keep `docker compose up` self-contained.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", "--timeout", "60", "wsgi:app"]
