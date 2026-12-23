# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Custom Django test runner isolating rate-limit Redis/local windows per test method."""
import unittest

from django.test.runner import DiscoverRunner


def _reset_rate_limit_state():
    from apps.core.rate_limit import reset_local_state
    from apps.core.redis_client import get_redis, reset_redis_client
    from apps.core.throttling import (
        AIGenerationDailyThrottle,
        AIGenerationHourlyThrottle,
        AIGenerationIPHourlyThrottle,
        AuthDataIPThrottle,
        AuthDataUserThrottle,
        IPBurstRateThrottle,
        PublicEndpointRateLimitMiddleware,
        ResilientRateThrottle,
        UserBurstRateThrottle,
    )

    reset_local_state()
    reset_redis_client()
    PublicEndpointRateLimitMiddleware.clear_fallback_history()
    for cls in (
        ResilientRateThrottle,
        IPBurstRateThrottle,
        UserBurstRateThrottle,
        AIGenerationHourlyThrottle,
        AIGenerationDailyThrottle,
        AIGenerationIPHourlyThrottle,
        AuthDataUserThrottle,
        AuthDataIPThrottle,
    ):
        cls.clear_fallback_history()

    try:
        r = get_redis()
        if r is not None:
            # Clear every key: rate-limit windows, SSE slots, AI budgets/circuit
            # breakers, job records, and caches all leak across tests otherwise.
            # This runs only under the test runner against the test Redis.
            keys = list(r.scan_iter(count=500))
            if keys:
                r.delete(*keys)
    except Exception:
        # Tests intentionally mock Redis failures; ignore cleanup errors.
        return


def _iter_tests(suite):
    """Yield individual test cases from a (possibly nested) unittest suite."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_tests(item)
        else:
            yield item


class CodeSentinelTestRunner(DiscoverRunner):
    """Ensure every test method starts with clean rate-limit / Redis state."""

    def run_suite(self, suite, **kwargs):
        for test in _iter_tests(suite):
            orig_setup = getattr(test, '_pre_setup', None)
            if callable(orig_setup):
                def _wrapped_pre_setup(_orig=orig_setup):
                    _reset_rate_limit_state()
                    return _orig()
                test._pre_setup = _wrapped_pre_setup
        return super().run_suite(suite, **kwargs)
