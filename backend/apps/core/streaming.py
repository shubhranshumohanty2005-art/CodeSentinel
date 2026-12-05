"""
Server-Sent Events (SSE) streaming helpers for long-running AI & scan endpoints.

Guarantees:
- JSON-safe serialization (sets, tuples, datetimes, dataclasses normalized)
- At least and at most one terminal event (`result` or `error`)
- 10s keep-alive heartbeats (`: keep-alive`) so proxies do not close idle streams
- Reverse-proxy buffering disabled (`X-Accel-Buffering: no`, `Cache-Control: no-cache, no-transform`)
"""
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
import json
import logging
import math
import queue
import threading
from django.http import StreamingHttpResponse
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)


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


def sse_job_response(worker_fn, heartbeat_seconds=10.0):
    """
    Run `worker_fn(emit)` in a background thread and stream SSE frames.

    Always emits a single terminal `result` or `error` event even if the worker
    raises unexpectedly or exits cleanly without calling `emit('result', ...)`.
    Emits `: keep-alive` comments every `heartbeat_seconds` (default 10s).
    """
    q = queue.Queue()
    done_sentinel = object()
    terminal_lock = threading.Lock()
    terminal_emitted = False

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

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    def event_stream():
        streamed_terminal = False
        try:
            while True:
                try:
                    item = q.get(timeout=heartbeat_seconds)
                except queue.Empty:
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
            if not streamed_terminal:
                logger.debug("SSE generator closed without yielding a terminal event")

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache, no-transform'
    response['X-Accel-Buffering'] = 'no'
    response['Connection'] = 'keep-alive'
    return response
