FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    AGOBACKUP_DATA_DIR=/data \
    AGOBACKUP_BACKUP_DIR=/backups

WORKDIR /app

# Dependencies first so application edits don't bust the layer cache.
COPY pyproject.toml README.md ./
COPY agobackup/__init__.py ./agobackup/__init__.py
RUN pip install --no-cache-dir .

COPY agobackup ./agobackup
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
RUN pip install --no-cache-dir --no-deps .

RUN useradd --system --uid 10001 --create-home agobackup \
    && mkdir -p /data /backups \
    && chown -R agobackup:agobackup /data /backups /app
USER agobackup

EXPOSE 8000
VOLUME ["/data", "/backups"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "agobackup.main:app", "--host", "0.0.0.0", "--port", "8000"]
