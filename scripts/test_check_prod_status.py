# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for scripts/check-prod-status.py."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).with_name('check-prod-status.py')
SPEC = importlib.util.spec_from_file_location('check_prod_status', SCRIPT_PATH)
assert SPEC and SPEC.loader
status_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(status_mod)


def _sample_unknown_snapshot() -> dict:
    return {
        'status': 'operational',
        'service': 'codesentinel-backend',
        'version': '1.4.1',
        'timestamp': '2026-12-24T03:38:00+00:00',
        'ai': {
            'enabled': None,
            'daily_budget': None,
            'daily_used': None,
            'quota_exhausted': None,
            'open_circuits': [],
        },
        'providers': {
            'nvidia': {'status': 'unknown', 'used': None, 'cap': None, 'percent': None},
            'gemini': {'status': 'unknown', 'used': None, 'cap': None, 'percent': None},
            'groq': {'status': 'unknown', 'used': None, 'cap': None, 'percent': None},
        },
        'rate_limit': {
            'active': False,
            'last_errors': [],
            'redis_budget': {'budget': 10000, 'used': 120, 'percent': 1.2, 'mode': 'normal'},
        },
        'snapshot': {'available': False, 'captured_at': None, 'max_age_seconds': 600},
    }


def _sample_live_snapshot(*, quota_exhausted: object = False, open_circuits: list | None = None) -> dict:
    payload = _sample_unknown_snapshot()
    payload['ai'] = {
        'enabled': True,
        'daily_budget': 100,
        'daily_used': 5,
        'quota_exhausted': quota_exhausted,
        'open_circuits': [] if open_circuits is None else open_circuits,
    }
    payload['providers'] = {
        'nvidia': {'status': 'ok', 'used': 5, 'cap': 100, 'percent': 5.0},
        'gemini': {'status': 'ok', 'used': 0, 'cap': 100, 'percent': 0.0},
        'groq': {'status': 'ok', 'used': 0, 'cap': 100, 'percent': 0.0},
    }
    payload['snapshot'] = {
        'available': True,
        'captured_at': '2026-12-24T03:35:00+00:00',
        'max_age_seconds': 600,
    }
    return payload


class CheckProdStatusTests(unittest.TestCase):
    def test_unknown_snapshot_null_quota_passes(self):
        result = status_mod.evaluate_backend_status(200, _sample_unknown_snapshot())
        self.assertTrue(result['ok'])
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['warnings'], [])
        self.assertEqual(result['consecutive_non_normal'], 0)

    def test_unknown_snapshot_string_unknown_quota_passes(self):
        payload = _sample_unknown_snapshot()
        payload['ai']['quota_exhausted'] = 'unknown'
        result = status_mod.evaluate_backend_status(200, payload)
        self.assertTrue(result['ok'])
        self.assertEqual(result['errors'], [])

    def test_live_snapshot_ok_passes(self):
        result = status_mod.evaluate_backend_status(200, _sample_live_snapshot())
        self.assertTrue(result['ok'])
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['warnings'], [])

    def test_live_snapshot_null_quota_passes(self):
        result = status_mod.evaluate_backend_status(200, _sample_live_snapshot(quota_exhausted=None))
        self.assertTrue(result['ok'])

    def test_live_snapshot_invalid_quota_fails(self):
        result = status_mod.evaluate_backend_status(200, _sample_live_snapshot(quota_exhausted='missing'))
        self.assertFalse(result['ok'])
        self.assertIn('ai.quota_exhausted', result['detail'])

    def test_live_snapshot_missing_quota_fails(self):
        payload = _sample_live_snapshot()
        del payload['ai']['quota_exhausted']
        result = status_mod.evaluate_backend_status(200, payload)
        self.assertFalse(result['ok'])
        self.assertIn('ai.quota_exhausted', result['detail'])

    def test_live_snapshot_int_quota_fails(self):
        result = status_mod.evaluate_backend_status(200, _sample_live_snapshot(quota_exhausted=1))
        self.assertFalse(result['ok'])
        self.assertIn('ai.quota_exhausted', result['detail'])

    def test_non_200_http_status_fails(self):
        result = status_mod.evaluate_backend_status(503, _sample_unknown_snapshot())
        self.assertFalse(result['ok'])
        self.assertIn('HTTP 503', result['detail'])

    def test_degraded_top_level_status_fails(self):
        payload = _sample_unknown_snapshot()
        payload['status'] = 'degraded'
        result = status_mod.evaluate_backend_status(200, payload)
        self.assertFalse(result['ok'])
        self.assertIn('degraded', result['detail'])

    def test_last_errors_max_requests_limit_exceeded_fails(self):
        payload = _sample_unknown_snapshot()
        payload['rate_limit']['last_errors'] = [
            {'exception': 'UpstashError', 'error': 'max_requests_limit_exceeded', 'path': 'rest'}
        ]
        result = status_mod.evaluate_backend_status(200, payload)
        self.assertFalse(result['ok'])
        self.assertIn('max_requests_limit_exceeded', result['detail'])

    def test_last_errors_max_daily_request_limit_exceeded_fails(self):
        payload = _sample_unknown_snapshot()
        payload['rate_limit']['last_errors'] = ['ERR max_daily_request_limit_exceeded']
        result = status_mod.evaluate_backend_status(200, payload)
        self.assertFalse(result['ok'])
        self.assertIn('max_daily_request_limit_exceeded', result['detail'])

    def test_redis_budget_non_normal_warns_first_fails_second_then_recovers(self):
        payload = _sample_unknown_snapshot()
        payload['rate_limit']['redis_budget']['mode'] = 'conserve'

        first = status_mod.evaluate_backend_status(200, payload, prev_consecutive_non_normal=0)
        self.assertTrue(first['ok'])
        self.assertEqual(first['consecutive_non_normal'], 1)
        self.assertEqual(len(first['warnings']), 1)
        self.assertIn('conserve', first['warnings'][0])

        second = status_mod.evaluate_backend_status(
            200,
            payload,
            prev_consecutive_non_normal=first['consecutive_non_normal'],
        )
        self.assertFalse(second['ok'])
        self.assertEqual(second['consecutive_non_normal'], 2)
        self.assertIn('2 consecutive runs', second['detail'])

        recovered = status_mod.evaluate_backend_status(
            200,
            _sample_unknown_snapshot(),
            prev_consecutive_non_normal=second['consecutive_non_normal'],
        )
        self.assertTrue(recovered['ok'])
        self.assertEqual(recovered['consecutive_non_normal'], 0)

    def test_open_circuits_and_quota_exhausted_warnings_and_fail(self):
        warned = status_mod.evaluate_backend_status(
            200,
            _sample_live_snapshot(quota_exhausted=True, open_circuits=['nvidia']),
        )
        self.assertTrue(warned['ok'])
        self.assertEqual(len(warned['warnings']), 2)

        failed = status_mod.evaluate_backend_status(
            200,
            _sample_live_snapshot(open_circuits=['nvidia', 'gemini', 'groq']),
        )
        self.assertFalse(failed['ok'])
        self.assertIn('All AI provider circuits open', failed['detail'])

    def test_state_roundtrip_and_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            state_file = tmp / 'state.json'
            payload_file = tmp / 'status.json'
            payload = _sample_unknown_snapshot()
            payload['rate_limit']['redis_budget']['mode'] = 'conserve'
            payload_file.write_text(json.dumps(payload), encoding='utf-8')

            rc1 = status_mod.main(['--json-file', str(payload_file), '--state-file', str(state_file)])
            self.assertEqual(rc1, 0)
            self.assertEqual(status_mod.load_monitor_state(state_file)['consecutive_non_normal'], 1)

            rc2 = status_mod.main(['--json-file', str(payload_file), '--state-file', str(state_file)])
            self.assertEqual(rc2, 1)
            self.assertEqual(status_mod.load_monitor_state(state_file)['consecutive_non_normal'], 2)

            payload['rate_limit']['redis_budget']['mode'] = 'normal'
            payload_file.write_text(json.dumps(payload), encoding='utf-8')
            rc3 = status_mod.main(['--json-file', str(payload_file), '--state-file', str(state_file)])
            self.assertEqual(rc3, 0)
            self.assertEqual(status_mod.load_monitor_state(state_file)['consecutive_non_normal'], 0)


if __name__ == '__main__':
    unittest.main()
