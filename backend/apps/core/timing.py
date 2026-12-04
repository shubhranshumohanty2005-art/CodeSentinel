"""
Request timing middleware and sub-call instrumentation helpers.

Records per-request total duration plus fine-grained sub-call timers
(Firebase token verify, Firestore, RTDB, Redis, Fernet decrypt, GitHub API,
and AI provider calls) and exposes them via the standard `Server-Timing` header.
"""
import logging
import threading
import time
from contextlib import contextmanager

logger = logging.getLogger('codesentinel.timing')

_local = threading.local()


def _get_timings_list():
    timings = getattr(_local, 'timings', None)
    if timings is None:
        return None
    return timings


def start_request_timings():
    """Initialize thread-local timing storage for the current request."""
    _local.timings = []


def clear_request_timings():
    """Clear thread-local timing storage at the end of a request."""
    _local.timings = None


def record_timing(name, duration_ms, desc=None):
    """Record a timed step (in milliseconds) for the active request."""
    timings = _get_timings_list()
    if timings is None:
        return
    timings.append((name, round(duration_ms, 2), desc))


@contextmanager
def timed(name, desc=None):
    """Context manager that measures elapsed wall time and records it."""
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        record_timing(name, elapsed_ms, desc=desc)
        logger.debug('[TIMER] %s: %.2fms%s', name, elapsed_ms, f' ({desc})' if desc else '')


def format_server_timing(timings, total_ms):
    """Aggregate timings by metric name and format a Server-Timing header value."""
    aggregated = {}
    order = []
    for name, dur_ms, desc in timings:
        safe_name = ''.join(c if c.isalnum() or c in ('_', '-') else '_' for c in name)
        if safe_name not in aggregated:
            aggregated[safe_name] = {'dur': 0.0, 'desc': desc}
            order.append(safe_name)
        aggregated[safe_name]['dur'] += dur_ms

    parts = []
    for key in order:
        entry = aggregated[key]
        item = f"{key};dur={entry['dur']:.2f}"
        if entry['desc']:
            clean_desc = str(entry['desc']).replace('"', "'")
            item += f';desc="{clean_desc}"'
        parts.append(item)

    parts.append(f"total;dur={total_ms:.2f}")
    return ', '.join(parts), {k: round(v['dur'], 2) for k, v in aggregated.items()}


class TimingMiddleware:
    """Django middleware that logs per-request duration and sets Server-Timing."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start_request_timings()
        t0 = time.perf_counter()
        try:
            response = self.get_response(request)
        finally:
            total_ms = (time.perf_counter() - t0) * 1000.0
            timings = _get_timings_list() or []
            clear_request_timings()

        header_value, breakdown = format_server_timing(timings, total_ms)
        if response is not None:
            response['Server-Timing'] = header_value
            response['X-Response-Time-Ms'] = f"{total_ms:.2f}"

        logger.info(
            '[TIMING] %s %s status=%s total=%.2fms breakdown=%s',
            request.method,
            request.path,
            getattr(response, 'status_code', '?'),
            total_ms,
            breakdown,
        )
        return response
