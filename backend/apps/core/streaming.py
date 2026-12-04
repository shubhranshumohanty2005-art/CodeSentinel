"""
Server-Sent Events (SSE) streaming helpers for long-running AI endpoints.

Allows views to stream live progress & final JSON payloads over HTTP
while keeping Firebase RTDB job_status updates intact.
"""
import json
import queue
import threading
from django.http import StreamingHttpResponse


def wants_stream(request):
    """Return True if the client requested SSE streaming."""
    stream_param = str(request.GET.get('stream', '')).lower()
    if stream_param in ('1', 'true', 'yes'):
        return True
    accept = request.META.get('HTTP_ACCEPT', '')
    return 'text/event-stream' in accept


def format_sse(event_name, payload):
    """Format a single Server-Sent Event frame."""
    data = json.dumps(payload, default=str)
    return f"event: {event_name}\ndata: {data}\n\n"


def sse_job_response(worker_fn):
    """
    Run `worker_fn(emit)` in a background thread and stream SSE frames.

    `emit(event_name, payload)` queues events to the client; a sentinel
    closes the stream cleanly. Heartbeats are emitted every 10s to keep
    reverse proxies from closing idle connections.
    """
    q = queue.Queue()
    done_sentinel = object()

    def emit(event_name, payload):
        q.put((event_name, payload))

    def _run():
        try:
            worker_fn(emit)
        except Exception as exc:
            q.put(('error', {'error': str(exc)}))
        finally:
            q.put(done_sentinel)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    def event_stream():
        while True:
            try:
                item = q.get(timeout=10)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if item is done_sentinel:
                break
            event_name, payload = item
            yield format_sse(event_name, payload)

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache, no-transform'
    response['X-Accel-Buffering'] = 'no'
    return response
