"""Unit tests for core middleware, timing instrumentation, and auth/cache helpers."""
from unittest.mock import patch
from django.test import TestCase, Client
from apps.core.timing import timed, start_request_timings, clear_request_timings, _get_timings_list


class TimingMiddlewareTests(TestCase):
    """Verify Server-Timing and X-Response-Time-Ms headers are emitted."""

    def test_server_timing_header_on_health(self):
        client = Client()
        response = client.get('/api/health/?deep=false')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Server-Timing', response)
        self.assertIn('total;dur=', response['Server-Timing'])
        self.assertIn('X-Response-Time-Ms', response)

    def test_timed_context_records_sub_calls(self):
        start_request_timings()
        try:
            with timed('github_api', desc='/user/repos'):
                pass
            timings = _get_timings_list()
            self.assertEqual(len(timings), 1)
            self.assertEqual(timings[0][0], 'github_api')
            self.assertEqual(timings[0][2], '/user/repos')
        finally:
            clear_request_timings()
