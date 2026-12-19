"""
Server-Sent Events (SSE) streaming helpers for long-running AI & scan endpoints.

Guarantees:
- JSON-safe serialization (sets, tuples, datetimes, dataclasses normalized)
- At least and at most one terminal event (`result` or `error`)
- 10s keep-alive heartbeats (`: keep-alive`) so proxies do not close idle streams
- Hard max stream duration (`SSE_MAX_DURATION_SECONDS`, default 85s < Gunicorn 90s timeout)
- Per-user concurrent stream cap (`SSE_MAX_CONCURRENT_PER_USER`, default 2) backed by Redis
- Reverse-proxy buffering disabled (`X-Accel-Buffering: no`, `Cache-Control: no-cache, no-transform`)
"""
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
import hashlib
import json
import logging
import math
import os
import queue
import threading
import time
from django.http import JsonResponse, StreamingHttpResponse
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)

_local_stream_lock = threading.Lock()
_local_stream_counts: dict[str, int] = {}


def get_max_stream_duration(override: float | None = None) -> float:
    """Return hard max SSE stream duration in seconds (default 85s, clamped 0.05..120s)."""
    if override is not None:
        return max(0.05, min(120.0, float(override)))
    try:
        raw = float(os.getenv('SSE_MAX_DURATION_SECONDS', '85.0'))
        if not math.isfinite(raw):
            return 85.0
        return max(1.0, min(120.0, raw))
    except (TypeError, ValueError):
        return 85.0


def get_max_concurrent_streams_per_user(override: int | None = None) -> int:
    """Return max simultaneous SSE streams per authenticated user (default 2)."""
    if override is not None:
        return max(1, int(override))
    try:
        return max(1, int(os.getenv('SSE_MAX_CONCURRENT_PER_USER', '2')))
    except (TypeError, ValueError):
        return 2


def _stream_slot_key(uid: str) -> str:
    digest = hashlib.sha256(str(uid).encode('utf-8')).hexdigest()[:16]
    return f'sse_active:u:{digest}'


def _acquire_stream_slot(uid: str | None, max_concurrent: int, ttl_seconds: int) -> tuple[bool, str]:
    """
    Acquire a concurrent SSE stream slot for `uid`.
    Uses atomic Redis INCR/DECR with TTL safety net; falls back to a bounded
    in-process counter if Redis is unavailable (never bricks streams on cache hiccup).
    """
    if not uid:
        return True, 'unscoped'
    key = _stream_slot_key(uid)
    try:
        from apps.core.redis_client import get_redis
        r = get_redis()
        if r is not None:
            count = int(r.incr(key))
            if count == 1:
                r.expire(key, max(30, int(ttl_seconds)))
            if count > max_concurrent:
                try:
                    new_val = int(r.decr(key))
                    if new_val <= 0:
                        r.delete(key)
                except Exception:
                    pass
                return False, 'redis'
            return True, 'redis'
    except Exception as exc:
        logger.warning('SSE slot Redis check failed (using local fallback): %s', type(exc).__name__)

    with _local_stream_lock:
        current = _local_stream_counts.get(key, 0)
        if current >= max_concurrent:
            return False, 'local'
        _local_stream_counts[key] = current + 1
    return True, 'local'


def _release_stream_slot(uid: str | None, backend: str) -> None:
    """Release a previously acquired SSE stream slot safely (idempotent guard in caller)."""
    if not uid or backend == 'unscoped':
        return
    key = _stream_slot_key(uid)
    if backend == 'redis':
        try:
            from apps.core.redis_client import get_redis
            r = get_redis()
            if r is not None:
                val = int(r.decr(key))
                if val <= 0:
                    r.delete(key)
                return
        except Exception as exc:
            logger.warning('SSE slot Redis release failed: %s', type(exc).__name__)
        return

    with _local_stream_lock:
        current = _local_stream_counts.get(key, 0)
        if current <= 1:
            _local_stream_counts.pop(key, None)
        else:
            _local_stream_counts[key] = current - 1


def reset_local_stream_counts() -> None:
    """Clear in-process SSE concurrent stream counters (intended for tests)."""
    with _local_stream_lock:
        _local_stream_counts.clear()


def make_json_safe(value):
    """Recursively normalize non-JSON types (sets, tuples, dates, dataclasses) into JSON-safe primitives."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    if is_dataclass(value) and not isinstance(value, type):
        return make_json_safe(asdict(value))
    if isinstance(value, dict):
        return {str(k): make_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [make_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [make_json_safe(item) for item in value]
        return sorted(items, key=lambda x: str(x))
    return str(value)


def wants_stream(request):
    """Return True if the client requested SSE streaming."""
    stream_param = str(request.GET.get('stream', '')).lower()
    if stream_param in ('1', 'true', 'yes'):
        return True
    accept = request.META.get('HTTP_ACCEPT', '')
    return 'text/event-stream' in accept


def format_sse(event_name, payload):
    """Format a single Server-Sent Event frame with JSON-safe normalization."""
    try:
        safe_payload = make_json_safe(payload)
        data = json.dumps(safe_payload, allow_nan=False, default=str)
    except Exception as exc:
        logger.error("Failed to serialize SSE payload (%s): %s", type(exc).__name__, redact_line_secrets(str(exc)))
        fallback = json.dumps({'error': 'Failed to serialize scan result', 'code': 'SERIALIZATION_ERROR'})
        return f"event: error\ndata: {fallback}\n\n"
    return f"event: {event_name}\ndata: {data}\n\n"


def sse_job_response(
    worker_fn,
    heartbeat_seconds=10.0,
    *,
    uid=None,
    max_duration_seconds=None,
    max_concurrent_per_user=None,
):
    """
    Run `worker_fn(emit)` in a background thread and stream SSE frames.

    Always emits a single terminal `result` or `error` event even if the worker
    raises unexpectedly, exceeds `max_duration_seconds`, or exits without calling
    `emit('result', ...)`. Enforces a per-user concurrent stream cap when `uid` is provided.
    """
    max_duration = get_max_stream_duration(max_duration_seconds)
    max_concurrent = get_max_concurrent_streams_per_user(max_concurrent_per_user)
    slot_ttl = int(math.ceil(max_duration)) + 30

    acquired, slot_backend = _acquire_stream_slot(uid, max_concurrent, slot_ttl)
    if not acquired:
        resp = JsonResponse(
            {
                'error': 'Too many concurrent streams. Please wait for an active scan to finish.',
                'code': 'CONCURRENT_STREAM_LIMIT',
                'retryAfter': 10,
            },
            status=429,
        )
        resp['Retry-After'] = '10'
        return resp

    q = queue.Queue()
    done_sentinel = object()
    terminal_lock = threading.Lock()
    terminal_emitted = False
    slot_lock = threading.Lock()
    slot_released = False

    def _release_once():
        nonlocal slot_released
        with slot_lock:
            if slot_released:
                return
            slot_released = True
        _release_stream_slot(uid, slot_backend)

    def emit(event_name, payload):
        nonlocal terminal_emitted
        if event_name in ('result', 'error'):
            with terminal_lock:
                if terminal_emitted:
                    return
                terminal_emitted = True
        q.put((event_name, make_json_safe(payload)))

    def _run():
        try:
            worker_fn(emit)
        except Exception as exc:
            logger.error(
                "SSE worker crashed (%s): %s",
                type(exc).__name__,
                redact_line_secrets(str(exc)),
            )
            emit('error', {
                'error': 'Internal server error while running scan.',
                'code': 'INTERNAL_ERROR',
                'status_code': 500,
            })
        finally:
            with terminal_lock:
                missing_terminal = not terminal_emitted
            if missing_terminal:
                logger.error("SSE worker exited without emitting a terminal event")
                emit('error', {
                    'error': 'Scan finished without producing a result.',
                    'code': 'STREAM_ABORTED',
                    'status_code': 500,
                })
            q.put(done_sentinel)
            _release_once()

    thread = threading.Thread(target=_run, daemon=True)
    try:
        thread.start()
    except Exception:
        _release_once()
        raise

    deadline = time.monotonic() + max_duration

    def event_stream():
        streamed_terminal = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not streamed_terminal:
                        streamed_terminal = True
                        logger.warning('SSE stream hit max duration (%.1fs)', max_duration)
                        yield format_sse('error', {
                            'error': 'Stream timed out before the scan completed.',
                            'code': 'STREAM_TIMEOUT',
                            'status_code': 504,
                        })
                    break
                wait_timeout = min(heartbeat_seconds, remaining)
                try:
                    item = q.get(timeout=wait_timeout)
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        continue
                    yield ": keep-alive\n\n"
                    continue
                if item is done_sentinel:
                    break
                event_name, payload = item
                if event_name in ('result', 'error'):
                    streamed_terminal = True
                yield format_sse(event_name, payload)
        except GeneratorExit:
            logger.info("SSE client disconnected before stream completed")
            raise
        except Exception as exc:
            logger.error(
                "SSE generator error (%s): %s",
                type(exc).__name__,
                redact_line_secrets(str(exc)),
            )
            if not streamed_terminal:
                streamed_terminal = True
                yield format_sse('error', {
                    'error': 'Streaming error occurred while delivering scan result.',
                    'code': 'STREAM_ERROR',
                    'status_code': 500,
                })
        finally:
            _release_once()
            if not streamed_terminal:
                logger.debug("SSE generator closed without yielding a terminal event")

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache, no-transform'
    response['X-Accel-Buffering'] = 'no'
    response['Connection'] = 'keep-alive'
    return response
