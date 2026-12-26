# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Gunicorn production configuration for CodeSentinel backend (Render Free 512 MB / 2x8 gthread)."""
import os

bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
worker_class = "gthread"
workers = int(os.getenv("GUNICORN_WORKERS", "2"))
threads = int(os.getenv("GUNICORN_THREADS", "8"))
preload_app = True

# Keep worker timeout strictly below Render's HTTP request limit (~100-120s)
timeout = int(os.getenv("GUNICORN_TIMEOUT", "90"))
graceful_timeout = int(os.getenv("GUNICORN_GRACEFUL_TIMEOUT", "30"))
keepalive = int(os.getenv("GUNICORN_KEEPALIVE", "5"))

# Recycle workers periodically to prevent slow memory creep on 512 MB instances
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", "1000"))
max_requests_jitter = int(os.getenv("GUNICORN_MAX_REQUESTS_JITTER", "100"))

# Slow-loris & oversized header limits protecting the 2x8 thread pool
limit_request_line = int(os.getenv("GUNICORN_LIMIT_REQUEST_LINE", "4094"))
limit_request_fields = int(os.getenv("GUNICORN_LIMIT_REQUEST_FIELDS", "100"))
limit_request_field_size = int(os.getenv("GUNICORN_LIMIT_REQUEST_FIELD_SIZE", "8190"))

accesslog = "-"
errorlog = "-"
loglevel = os.getenv("GUNICORN_LOG_LEVEL", "info")


def post_fork(server, worker):
    """Reset inherited Redis state and start the per-worker job queue consumer after fork."""
    try:
        from apps.core.redis_client import reset_redis_client
        reset_redis_client()
    except Exception:
        server.log.warning("Failed to reset Redis client in post_fork (worker=%s)", worker.pid)
    try:
        from apps.core.job_queue import start_queue_worker_once
        start_queue_worker_once()
    except Exception as exc:
        server.log.warning("Job queue worker failed to start in post_fork: %s", type(exc).__name__)


def worker_exit(server, worker):
    """Stop the per-worker job queue consumer cleanly on worker shutdown."""
    try:
        from apps.core.job_queue import stop_queue_worker
        stop_queue_worker(timeout=1.0)
    except Exception:
        pass
