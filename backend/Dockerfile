# ── Stage 1: Build virtual environment & wheels ──────────────────────────────
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r requirements.txt \
    && rm -rf /opt/venv/lib/python3.12/site-packages/pip* \
              /opt/venv/lib/python3.12/site-packages/setuptools* \
              /opt/venv/lib/python3.12/site-packages/wheel* \
              /opt/venv/lib/python3.12/site-packages/_distutils_hack \
              /opt/venv/lib/python3.12/site-packages/distutils-precedence.pth \
              /opt/venv/bin/pip*


# ── Stage 2: Minimal non-root runtime ────────────────────────────────────────
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Ensure root CA certificates are present for HTTPS & rediss:// TLS connections
# and strip build-time pip/ensurepip from runtime base image
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
              /usr/local/lib/python3.12/site-packages/pip* \
              /usr/local/lib/python3.12/ensurepip \
              /usr/local/bin/pip*

# Create unprivileged runtime user
RUN groupadd --system appgroup \
    && useradd --system --gid appgroup --create-home appuser

# Copy prebuilt virtualenv only (no gcc or build tools in runtime)
COPY --from=builder /opt/venv /opt/venv

# Copy application source (.dockerignore excludes secrets, caches, .env)
COPY --chown=appuser:appgroup . .

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8000\")}/api/health', timeout=3)" || exit 1

CMD ["gunicorn", "codesentinel.wsgi:application", "-c", "gunicorn.conf.py"]
