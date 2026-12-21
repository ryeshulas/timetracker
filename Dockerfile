FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TIMETRACKER_DB=/data/timetracker.db \
    TZ=America/Los_Angeles

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY timetracker ./timetracker
COPY wsgi.py docker-entrypoint.sh ./

RUN useradd --create-home --uid 1000 app && mkdir -p /data && chown app:app /data \
    && chmod +x /app/docker-entrypoint.sh
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

# one process keeps timers, auto-invoicing and SQLite simple; threads handle concurrent requests
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--access-logfile", "-", "wsgi:app"]
