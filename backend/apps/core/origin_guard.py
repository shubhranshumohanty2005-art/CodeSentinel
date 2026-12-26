# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Hidden-origin verification middleware for Cloudflare Worker -> Render ingress."""
import hmac
import logging
import os
from django.http import JsonResponse

logger = logging.getLogger('codesentinel.security')

EDGE_SECRET_ENV = 'EDGE_ORIGIN_SECRET'
EXEMPT_PATHS = frozenset(('/api/health', '/api/health/'))


def get_edge_origin_secret():
    """Return configured EDGE_ORIGIN_SECRET (empty string disables enforcement)."""
    return (os.getenv(EDGE_SECRET_ENV) or '').strip()


def verify_edge_secret(request):
    """
    Compare incoming `X-Edge-Secret` against `EDGE_ORIGIN_SECRET` in constant time.
    Returns `(configured, verified)` tuple. Never logs header or secret values.
    """
    configured_secret = get_edge_origin_secret()
    if not configured_secret:
        return False, False
    provided = (request.META.get('HTTP_X_EDGE_SECRET') or '').strip()
    if not provided:
        return True, False
    verified = hmac.compare_digest(
        provided.encode('utf-8', errors='replace'),
        configured_secret.encode('utf-8'),
    )
    return True, verified


def is_edge_origin_verified(request):
    """
    Return True only when EDGE_ORIGIN_SECRET is configured and verified on this request.
    Reuses `request._edge_origin_verified` when already computed by middleware.
    """
    cached = getattr(request, '_edge_origin_verified', None)
    if cached is not None:
        return bool(cached)
    configured, verified = verify_edge_secret(request)
    return configured and verified


class EdgeOriginVerifyMiddleware:
    """
    Reject direct requests that bypass the Cloudflare Worker edge proxy.

    - Disabled when `EDGE_ORIGIN_SECRET` is unset or empty (keeps direct Render URL
      working during rollout and rollback).
    - Always exempts `/api/health` and `/api/health/` so Render/UptimeRobot probes
      never break, while still recording `request._edge_origin_verified` accurately.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        configured, verified = verify_edge_secret(request)
        if not configured:
            request._edge_origin_verified = False
            return self.get_response(request)

        request._edge_origin_verified = verified
        if request.path in EXEMPT_PATHS:
            return self.get_response(request)

        if not verified:
            logger.warning(
                'Blocked direct origin request without valid X-Edge-Secret (path=%s)',
                request.path,
            )
            return JsonResponse(
                {
                    'error': True,
                    'code': 'ORIGIN_ACCESS_DENIED',
                    'message': 'Direct origin access is forbidden.',
                    'status_code': 403,
                },
                status=403,
            )

        return self.get_response(request)
