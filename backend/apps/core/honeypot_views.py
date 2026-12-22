# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Decoy honeypot endpoints that detect automated clone/recon probes.

No legitimate UI calls these routes. Any hit logs a structured `clone_probe_detected`
warning (strictly with hashed IP/UID), sets a temporary Redis ban
(`rl:clone_ban:{actor_hash}`, TTL `HONEYPOT_BAN_SECONDS`, fail-open), and returns a
generic 404 JSON payload without disclosing that the endpoint is a decoy.
"""
from __future__ import annotations

import logging
import os
import re

from django.conf import settings
from django.http import JsonResponse

from apps.core import redis_client
from apps.core.rate_limit import _hash_component, get_client_ip

logger = logging.getLogger(__name__)

_DEFAULT_BAN_SECONDS = 3600
_SAFE_PATH_RE = re.compile(r'[^a-zA-Z0-9/_-]+')


def get_honeypot_ban_seconds() -> int:
    """Return temporary ban duration in seconds for clone-probe actors."""
    raw = os.getenv('HONEYPOT_BAN_SECONDS')
    if raw is not None and str(raw).strip():
        try:
            parsed = int(str(raw).strip())
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
    configured = getattr(settings, 'HONEYPOT_BAN_SECONDS', _DEFAULT_BAN_SECONDS)
    try:
        parsed = int(configured)
        return parsed if parsed > 0 else _DEFAULT_BAN_SECONDS
    except (TypeError, ValueError):
        return _DEFAULT_BAN_SECONDS


def _sanitize_path(raw_path: str) -> str:
    cleaned = _SAFE_PATH_RE.sub('_', (raw_path or '/').split('?', 1)[0])
    return cleaned[:128] or '/'


def _set_clone_ban(client_ip: str | None, user_id: str | None) -> None:
    """Store temporary Redis ban markers for the actor (fail-open on Redis errors)."""
    ttl = get_honeypot_ban_seconds()
    actors: list[str] = []
    if user_id:
        actors.append(_hash_component(str(user_id)))
    if client_ip and client_ip != 'unknown':
        ip_hash = _hash_component(client_ip)
        if ip_hash not in actors:
            actors.append(ip_hash)

    if not actors:
        return

    try:
        client = redis_client.get_redis()
        if client is None:
            return
        for actor_hash in actors:
            client.setex(f'rl:clone_ban:{actor_hash}', ttl, '1')
    except Exception as exc:
        logger.warning('Failed to persist honeypot ban in Redis (failing open): %s', type(exc).__name__)
    finally:
        # Invalidate the limiter's 60s "not banned" cache so the ban applies immediately.
        try:
            from apps.core.rate_limit import mark_clone_banned

            mark_clone_banned(client_ip, user_id)
        except Exception:
            pass


def honeypot_view(request):
    """Handle GET/POST hits against decoy endpoints with a generic 404 JSON response."""
    if request.method not in ('GET', 'POST'):
        return JsonResponse({'error': True, 'message': 'Not found.', 'status_code': 404}, status=404)

    client_ip = get_client_ip(request)
    user_id = getattr(request, 'user_id', None)
    ip_hash = _hash_component(client_ip)
    uid_hash = _hash_component(str(user_id)) if user_id else 'none'
    safe_path = _sanitize_path(getattr(request, 'path', '/'))

    logger.warning(
        'Clone probe detected path=%s ip_hash=%s uid_hash=%s',
        safe_path,
        ip_hash,
        uid_hash,
        extra={
            'event': 'clone_probe_detected',
            'ip_hash': ip_hash,
            'uid_hash': uid_hash,
            'path': safe_path,
        },
    )

    _set_clone_ban(client_ip, user_id)

    return JsonResponse({'error': True, 'message': 'Not found.', 'status_code': 404}, status=404)


__all__ = ['honeypot_view', 'get_honeypot_ban_seconds']
