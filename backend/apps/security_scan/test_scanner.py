# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Unit tests and performance benchmarks for the CodeSentinel pure-Python security scanner.
"""
import json
import logging
import os
import sys
import time
import tracemalloc
import unittest
from unittest.mock import MagicMock, patch

import requests

# Allow running directly via `python -m unittest` with `backend/` on sys.path
_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from apps.security_scan.deps import extract_dependencies_from_diff, query_osv_batch  # noqa: E402
from apps.security_scan.masking import mask_secret, redact_line_secrets  # noqa: E402
from apps.security_scan.rules import is_ignored_secret_path, shannon_entropy  # noqa: E402
from apps.security_scan.scanner import scan_pr_diff  # noqa: E402


def _make_diff(file_path: str, added_lines: list[str], *, start_line: int = 1,
               context_before: list[str] | None = None,
               removed_lines: list[str] | None = None) -> str:
    """Build a valid unified diff string for a single file."""
    ctx = context_before or []
    rem = removed_lines or []
    old_count = len(ctx) + len(rem)
    new_count = len(ctx) + len(added_lines)
    lines = [
        f'diff --git a/{file_path} b/{file_path}',
        f'--- a/{file_path}',
        f'+++ b/{file_path}',
        f'@@ -{start_line},{old_count} +{start_line},{new_count} @@',
    ]
    for c in ctx:
        lines.append(f' {c}')
    for r in rem:
        lines.append(f'-{r}')
    for a in added_lines:
        lines.append(f'+{a}')
    return '\n'.join(lines) + '\n'


def _assert_no_raw_secret_anywhere(test_case: unittest.TestCase, result: dict, raw_secret: str) -> None:
    """Assert the raw secret does not appear anywhere in the serialized scan output or markdownReport."""
    serialized = json.dumps(result)
    test_case.assertNotIn(raw_secret, serialized)
    test_case.assertNotIn(raw_secret, result.get('markdownReport', ''))


class MaskingTests(unittest.TestCase):
    """Tests for secret masking and line redaction."""

    def test_mask_secret_standard_length(self):
        masked = mask_secret('abcdefghijyz')
        self.assertEqual(masked, 'abcd******yz')
        self.assertTrue(masked.startswith('abcd'))
        self.assertTrue(masked.endswith('yz'))
        self.assertIn('***', masked)

    def test_mask_secret_short_strings_never_reveal_full_secret(self):
        for short in ('', 'a', 'ab', 'abcd', 'secret'):
            masked = mask_secret(short)
            self.assertRegex(masked, r'^\*+$')
            if short:
                self.assertNotIn(short, masked)

    def test_redact_line_secrets_with_extra_values_and_patterns(self):
        raw_gh = 'ghp_' + 'AbCdEfGhIjKlMnOpQrStUvWxYz123456'
        raw_custom = 'SuperCustomEntropySecret98765'
        line = f'TOKEN = "{raw_gh}"; EXTRA = "{raw_custom}"'
        redacted = redact_line_secrets(line, extra_values=[raw_custom])
        self.assertNotIn(raw_gh, redacted)
        self.assertNotIn(raw_custom, redacted)
        self.assertIn('ghp_', redacted)
        self.assertIn('Supe', redacted)


class SecretRulesTests(unittest.TestCase):
    """Tests covering all 9 secret types, masking, allowlists, and line mapping."""

    def test_all_nine_secret_types_detected_and_never_leaked(self):
        aws_id = 'AKIA' + 'Z7X9Q2M4P8R6T1W3'
        aws_secret = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYz9A8B7C6D5'
        gh_tok = 'ghp_' + '9xK2mP7vL4qR8zW3nB6yT1cU5jF0hD3a'
        google_key = 'AIza' + 'SyD9kL2mP4vQ7rT8wX1yZ3aB5cD6eF7gH8i'
        stripe_key = 'sk_live_' + '51Nx9K2mP7vL4qR8zW3nB6yT'
        slack_tok = 'xoxb-' + '1234567890-123456789012-AbCdEfGhIjKlMnOp'
        priv_key = '-----BEGIN RSA PRIVATE KEY-----'
        jwt_tok = (
            'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.'
            'eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.'
            'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c'
        )
        pwd_val = 'MyProdDbPass!992'
        entropy_val = 'K9#mP2$vL8@qR5!zW3&nB7*xY4^cT6'

        cases = [
            ('aws_key', 'critical', f'AWS_ID = "{aws_id}"', aws_id),
            ('aws_key', 'critical', f'aws_secret_access_key = "{aws_secret}"', aws_secret),
            ('github_token', 'critical', f'GH_TOKEN = "{gh_tok}"', gh_tok),
            ('google_api_key', 'high', f'GEMINI = "{google_key}"', google_key),
            ('stripe_key', 'critical', f'STRIPE = "{stripe_key}"', stripe_key),
            ('slack_token', 'critical', f'SLACK = "{slack_tok}"', slack_tok),
            ('private_key', 'critical', f'KEY = "{priv_key}"', priv_key),
            ('jwt', 'high', f'BEARER = "{jwt_tok}"', jwt_tok),
            ('password_assignment', 'high', f'password = "{pwd_val}"', pwd_val),
            ('high_entropy_string', 'medium', f'blob = "{entropy_val}"', entropy_val),
        ]

        for expected_rule, expected_sev, code_line, raw_secret in cases:
            with self.subTest(rule=expected_rule, line=code_line):
                diff = _make_diff('src/config.py', [code_line], start_line=10)
                with self.assertLogs('apps.security_scan', level='DEBUG') if False else _NullContext():
                    result = scan_pr_diff(diff, skip_dependency_check=True)
                self.assertEqual(result['secretsCount'], 1, msg=f'Unexpected secrets for {expected_rule}: {result}')
                finding = result['secrets'][0]
                self.assertEqual(finding['ruleId'], expected_rule)
                self.assertEqual(finding['severity'], expected_sev)
                self.assertEqual(finding['file'], 'src/config.py')
                self.assertEqual(finding['line'], 10)
                self.assertTrue(finding['maskedValue'].startswith(raw_secret[:4]))
                self.assertTrue(finding['maskedValue'].endswith(raw_secret[-2:]))
                self.assertIn('***', finding['maskedValue'])
                _assert_no_raw_secret_anywhere(self, result, raw_secret)

    def test_false_positive_allowlist_placeholders_nosec_and_paths(self):
        gh_tok = 'ghp_' + '9xK2mP7vL4qR8zW3nB6yT1cU5jF0hD3a'
        diff = '\n'.join([
            _make_diff('src/placeholders.py', [
                'api_key = "your_api_key_goes_here_12345"',
                'secret_key = "changeme_super_secret"',
                'password = "xxxx_dummy_password_0000"',
                'auth_token = "replace_me_with_real_token"',
                'aws_key = "AKIAIOSFODNN7EXAMPLE"',
                f'gh = "{gh_tok}"  # nosec',
                f'gh2 = "{gh_tok}"  // nosec',
                f'gh3 = "{gh_tok}"  # codesentinel:ignore',
                'url = "https://cdn.example.com/assets/very-long-static-bundle-name-1234567890.js"',
                'img = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"',
                'sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"',
            ]),
            _make_diff('.env.example', [f'GITHUB_TOKEN={gh_tok}']),
            _make_diff('tests/fixtures/mock_secrets.py', [f'TEST_TOKEN = "{gh_tok}"']),
            _make_diff('backend/testdata/creds.py', [f'TEST_TOKEN = "{gh_tok}"']),
        ])
        self.assertTrue(is_ignored_secret_path('.env.example'))
        self.assertTrue(is_ignored_secret_path('tests/fixtures/sample.py'))
        self.assertTrue(is_ignored_secret_path('backend/testdata/a.py'))
        self.assertTrue(is_ignored_secret_path('src/mock_secrets.json'))

        result = scan_pr_diff(diff, skip_dependency_check=True)
        self.assertEqual(result['secretsCount'], 0, msg=result['secrets'])
        self.assertEqual(result['verdict'], 'Safe')
        self.assertEqual(result['riskScore'], 0)

    def test_context_and_removed_lines_ignored_and_exact_line_mapping(self):
        gh_tok = 'ghp_' + '9xK2mP7vL4qR8zW3nB6yT1cU5jF0hD3a'
        aws_id = 'AKIA' + 'Z7X9Q2M4P8R6T1W3'
        diff = _make_diff(
            'backend/app.py',
            context_before=[
                f'OLD_CONTEXT_KEY = "{gh_tok}"',
                'x = 1',
            ],
            removed_lines=[
                f'REMOVED_KEY = "{gh_tok}"',
            ],
            added_lines=[
                'y = 2',
                f'NEW_KEY = "{aws_id}"',
            ],
            start_line=40,
        )
        result = scan_pr_diff(diff, skip_dependency_check=True)
        self.assertEqual(result['secretsCount'], 1)
        finding = result['secrets'][0]
        self.assertEqual(finding['file'], 'backend/app.py')
        # Line 40: context, Line 41: context, Line 42: y = 2, Line 43: NEW_KEY
        self.assertEqual(finding['line'], 43)
        self.assertEqual(finding['ruleId'], 'aws_key')
        self.assertEqual(result['verdict'], 'Block')

    def test_no_raw_secret_written_to_logs(self):
        gh_tok = 'ghp_' + '9xK2mP7vL4qR8zW3nB6yT1cU5jF0hD3a'
        diff = _make_diff('src/leak.py', [f'TOKEN = "{gh_tok}"'])
        with self.assertLogs('apps.security_scan', level='DEBUG') as cm:
            logging.getLogger('apps.security_scan.scanner').info('Starting scan')
            result = scan_pr_diff(diff, skip_dependency_check=True)
        joined_logs = '\n'.join(cm.output)
        self.assertNotIn(gh_tok, joined_logs)
        _assert_no_raw_secret_anywhere(self, result, gh_tok)


class RiskyPatternRulesTests(unittest.TestCase):
    """Tests covering all 11 risky code patterns and safe negatives."""

    def test_all_eleven_risky_patterns_detected(self):
        lines = [
            'result = eval(user_code)',
            'subprocess.run(cmd, shell=True)',
            'cursor.execute(f"SELECT * FROM users WHERE id = {uid}")',
            'el.innerHTML = userInput',
            'requests.get(url, verify=False)',
            'pwd_hash = hashlib.md5(password.encode()).hexdigest()',
            'conn = "https://admin:SecretPass99@db.internal.io/prod"',
            'CORS_ALLOW_ALL_ORIGINS = True',
            'DEBUG = True',
            'obj = pickle.loads(raw_bytes)',
            'data = open(os.path.join(base_dir, request.GET["file"]))',
        ]
        diff = _make_diff('backend/views.py', lines, start_line=1)
        result = scan_pr_diff(diff, skip_dependency_check=True)
        found_ids = [p['ruleId'] for p in result['patterns']]
        expected_ids = [
            'eval_exec',
            'command_injection',
            'sql_injection',
            'xss_dom_sink',
            'disabled_tls',
            'weak_hash',
            'credential_in_url',
            'wildcard_cors',
            'debug_mode',
            'insecure_deserialization',
            'path_traversal',
        ]
        for rule_id in expected_ids:
            self.assertIn(rule_id, found_ids)
        self.assertNotIn('SecretPass99', json.dumps(result))
        self.assertEqual(result['verdict'], 'Block')

    def test_sql_injection_all_four_forms_and_unsafe_yaml(self):
        lines = [
            'cursor.execute(f"SELECT * FROM users WHERE name = {name}")',
            'cursor.execute("UPDATE users SET role = %s" % role)',
            'cursor.execute("DELETE FROM items WHERE id = {}".format(item_id))',
            'cursor.execute("INSERT INTO logs VALUES (" + entry + ")")',
            'data = yaml.load(untrusted_yaml)',
        ]
        diff = _make_diff('backend/queries.py', lines)
        result = scan_pr_diff(diff, skip_dependency_check=True)
        rule_ids = [p['ruleId'] for p in result['patterns']]
        self.assertEqual(rule_ids.count('sql_injection'), 4)
        self.assertEqual(rule_ids.count('insecure_deserialization'), 1)

    def test_safe_code_does_not_trigger_patterns(self):
        lines = [
            'cursor.execute("SELECT * FROM users WHERE id = %s", (uid,))',
            'cfg = yaml.load(raw_yaml, Loader=yaml.SafeLoader)',
            'digest = hashlib.md5(file_bytes).hexdigest()',
            'with open("README.md") as f: data = f.read()',
            'el.textContent = userInput',
        ]
        diff = _make_diff('backend/safe.py', lines)
        result = scan_pr_diff(diff, skip_dependency_check=True)
        self.assertEqual(result['patternsCount'], 0, msg=result['patterns'])
        self.assertEqual(result['verdict'], 'Safe')


class DependencyAndOsvTests(unittest.TestCase):
    """Tests for dependency extraction across 5 formats and mocked OSV + Redis cache."""

    def test_extract_dependencies_all_five_formats_added_lines_only(self):
        diff = '\n'.join([
            _make_diff(
                'requirements.txt',
                added_lines=['django==4.2.0', 'requests>=2.31.0'],
                context_before=['celery==5.3.0'],
                removed_lines=['flask==1.0.0'],
            ),
            _make_diff(
                'pyproject.toml',
                added_lines=['"fastapi>=0.100.0"', '"uvicorn==0.24.0"'],
            ),
            _make_diff(
                'poetry.lock',
                added_lines=[
                    '[[package]]',
                    'name = "pydantic"',
                    'version = "2.5.0"',
                ],
                context_before=[
                    '[[package]]',
                    'name = "click"',
                    'version = "8.1.7"',
                ],
            ),
            _make_diff(
                'package.json',
                added_lines=[
                    '  "lodash": "^4.17.20",',
                    '  "axios": "~1.6.0"',
                ],
                context_before=['  "version": "1.0.0",', '  "react": "18.2.0",'],
            ),
            _make_diff(
                'package-lock.json',
                added_lines=[
                    '    "node_modules/minimist": {',
                    '      "version": "1.2.5"',
                ],
                context_before=[
                    '    "node_modules/chalk": {',
                    '      "version": "5.3.0"',
                ],
            ),
        ])
        deps = extract_dependencies_from_diff(diff)
        tuples = {(d['ecosystem'], d['package'], d['version']) for d in deps}
        self.assertIn(('PyPI', 'django', '4.2.0'), tuples)
        self.assertIn(('PyPI', 'requests', '2.31.0'), tuples)
        self.assertIn(('PyPI', 'fastapi', '0.100.0'), tuples)
        self.assertIn(('PyPI', 'uvicorn', '0.24.0'), tuples)
        self.assertIn(('PyPI', 'pydantic', '2.5.0'), tuples)
        self.assertIn(('npm', 'lodash', '4.17.20'), tuples)
        self.assertIn(('npm', 'axios', '1.6.0'), tuples)
        self.assertIn(('npm', 'minimist', '1.2.5'), tuples)
        # Ensure context/removed lines were NOT extracted
        self.assertNotIn(('PyPI', 'celery', '5.3.0'), tuples)
        self.assertNotIn(('PyPI', 'flask', '1.0.0'), tuples)
        self.assertNotIn(('PyPI', 'click', '8.1.7'), tuples)
        self.assertNotIn(('npm', 'react', '18.2.0'), tuples)
        self.assertNotIn(('npm', 'chalk', '5.3.0'), tuples)

    @patch('apps.security_scan.deps.get_redis', return_value=None)
    @patch('apps.security_scan.deps.requests.post')
    def test_osv_vulnerable_and_clean_responses(self, mock_post, _mock_redis):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            'results': [
                {
                    'vulns': [
                        {
                            'id': 'GHSA-xxxx-1111-2222',
                            'summary': 'Prototype Pollution in lodash',
                            'database_specific': {'severity': 'HIGH'},
                            'affected': [{'ranges': [{'events': [{'introduced': '0'}, {'fixed': '4.17.21'}]}]}],
                        }
                    ]
                },
                {'vulns': []},
            ]
        }
        mock_post.return_value = mock_resp

        diff = _make_diff('package-lock.json', [
            '    "node_modules/lodash": {',
            '      "version": "4.17.20"',
            '    "node_modules/safe-pkg": {',
            '      "version": "2.0.0"',
        ])
        result = scan_pr_diff(diff)
        # Lockfile is skipped for secret/pattern scanning, but still parsed for dependencies
        self.assertEqual(result['filesSkipped'], 1)
        self.assertEqual(result['filesScanned'], 0)
        self.assertEqual(result['dependencyStatus'], 'ok')
        self.assertEqual(result['dependenciesCount'], 1)
        dep = result['dependencies'][0]
        self.assertEqual(dep['package'], 'lodash')
        self.assertEqual(dep['fixedVersion'], '4.17.21')
        self.assertEqual(dep['severity'], 'high')
        self.assertEqual(result['verdict'], 'Review')

    @patch('apps.security_scan.deps.requests.post')
    @patch('apps.security_scan.deps.get_redis')
    def test_osv_redis_pipeline_cache_hit_and_ttl(self, mock_get_redis, mock_post):
        cached_payload = json.dumps([{
            'id': 'GHSA-cached-0001',
            'severity': 'critical',
            'summary': 'Cached RCE',
            'fixedVersion': '4.2.10',
            'aliases': ['CVE-2024-0001'],
        }])
        read_pipe = MagicMock()
        read_pipe.execute.return_value = [cached_payload]
        redis_client = MagicMock()
        redis_client.pipeline.return_value = read_pipe
        mock_get_redis.return_value = redis_client

        pkgs = [{'ecosystem': 'PyPI', 'package': 'django', 'version': '4.2.0', 'file': 'requirements.txt', 'line': 2}]
        findings, status, msg = query_osv_batch(pkgs)
        self.assertEqual(status, 'ok')
        self.assertIsNone(msg)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['id'], 'GHSA-cached-0001')
        mock_post.assert_not_called()

        # Now verify cache miss writes with ex=86400 via pipeline
        miss_read_pipe = MagicMock()
        miss_read_pipe.execute.return_value = [None]
        write_pipe = MagicMock()
        write_pipe.execute.return_value = [True]
        redis_client.pipeline.side_effect = [miss_read_pipe, write_pipe]

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {'results': [{'vulns': []}]}
        mock_post.return_value = mock_resp

        findings2, status2, _ = query_osv_batch(pkgs)
        self.assertEqual(status2, 'ok')
        self.assertEqual(findings2, [])
        write_pipe.set.assert_called_once_with('osv:v1:PyPI:django:4.2.0', '[]', ex=86400)

    @patch('apps.security_scan.deps.get_redis', return_value=None)
    @patch('apps.security_scan.deps.requests.get')
    @patch('apps.security_scan.deps.requests.post')
    def test_osv_minimal_batch_fetches_vuln_details(self, mock_post, mock_get, _mock_redis):
        batch_resp = MagicMock()
        batch_resp.raise_for_status.return_value = None
        batch_resp.json.return_value = {
            'results': [{'vulns': [{'id': 'GHSA-mini-0001', 'modified': '2025-01-01T00:00:00Z'}]}]
        }
        mock_post.return_value = batch_resp

        detail_resp = MagicMock()
        detail_resp.raise_for_status.return_value = None
        detail_resp.json.return_value = {
            'id': 'GHSA-mini-0001',
            'summary': 'Fetched detail summary',
            'database_specific': {'severity': 'CRITICAL'},
            'affected': [{'ranges': [{'events': [{'introduced': '0'}, {'fixed': '2.1.0'}]}]}],
        }
        mock_get.return_value = detail_resp

        pkgs = [{'ecosystem': 'PyPI', 'package': 'demo', 'version': '2.0.0', 'file': 'requirements.txt', 'line': 1}]
        findings, status, msg = query_osv_batch(pkgs)
        self.assertEqual(status, 'ok')
        self.assertIsNone(msg)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'critical')
        self.assertEqual(findings[0]['fixedVersion'], '2.1.0')
        self.assertEqual(findings[0]['summary'], 'Fetched detail summary')
        mock_get.assert_called_once()

    @patch('apps.security_scan.deps.get_redis', return_value=None)
    @patch('apps.security_scan.deps.requests.post', side_effect=requests.Timeout('OSV timed out'))
    def test_osv_timeout_fails_open_and_preserves_code_findings(self, _mock_post, _mock_redis):
        diff = '\n'.join([
            _make_diff('requirements.txt', ['django==4.2.0']),
            _make_diff('backend/views.py', ['subprocess.run(cmd, shell=True)']),
        ])
        result = scan_pr_diff(diff)
        self.assertEqual(result['dependencyStatus'], 'unavailable')
        self.assertEqual(result['dependencyMessage'], 'Dependency check unavailable')
        self.assertEqual(result['dependenciesCount'], 0)
        self.assertEqual(result['patternsCount'], 1)
        self.assertEqual(result['verdict'], 'Review')


class PerformanceAndCapTests(unittest.TestCase):
    """Tests for finding caps, time budget enforcement, and large-diff benchmarks."""

    def test_large_diff_respects_caps_and_finishes_under_two_seconds(self):
        # Generate a large synthetic diff (~12,000 added lines across 40 files)
        chunks = []
        for idx in range(40):
            lines = [f'val_{j} = {j}' for j in range(290)]
            # Inject risky lines so max_findings_per_file and max_findings_total trigger
            lines.extend(['eval(user_input)' for _ in range(10)])
            chunks.append(_make_diff(f'src/module_{idx}.py', lines))
        large_diff = '\n'.join(chunks)

        tracemalloc.start()
        t0 = time.perf_counter()
        result = scan_pr_diff(
            large_diff,
            time_budget_sec=2.0,
            max_findings_per_file=5,
            max_findings_total=30,
            skip_dependency_check=True,
        )
        elapsed_sec = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertLess(elapsed_sec, 2.0)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(result['secretsCount'] + result['patternsCount'], 30)
        self.assertGreater(peak_bytes, 0)

    def test_time_budget_truncates_cleanly(self):
        lines = [f'safe_var_{i} = {i}' for i in range(5000)]
        large_diff = _make_diff('src/huge_clean.py', lines)
        result = scan_pr_diff(large_diff, time_budget_sec=0.0, skip_dependency_check=True)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['verdict'], 'Safe')

    def test_entropy_helper(self):
        self.assertEqual(shannon_entropy(''), 0.0)
        self.assertEqual(shannon_entropy('aaaaaaaaaaaa'), 0.0)
        self.assertGreater(shannon_entropy('K9#mP2$vL8@qR5!zW3&nB7*xY4^cT6'), 4.2)

    def test_long_100kb_line_masks_secret_and_never_leaks(self):
        raw_aws = 'AKIAZ7X9Q2M4K8P1W3L5'
        long_line = f'const cfg = "{raw_aws}"; // ' + ('x' * 100_000)
        diff = _make_diff('src/bundle.js', [long_line])
        t0 = time.perf_counter()
        result = scan_pr_diff(diff, skip_dependency_check=True)
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertGreaterEqual(result['secretsCount'], 1)
        serialized = json.dumps(result)
        self.assertNotIn(raw_aws, serialized)

    @patch('apps.security_scan.deps.get_redis', return_value=None)
    @patch('apps.security_scan.deps.requests.post')
    def test_osv_batch_chunks_500_caps_1000_and_caps_oversized_response(self, mock_post, _mock_redis):
        from apps.security_scan.deps import query_osv_batch

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.headers = {}
        ok_resp.iter_content.return_value = [b'{"results": [{"vulns": []}]}']
        mock_post.return_value = ok_resp

        pkgs = [
            {'ecosystem': 'npm', 'package': f'pkg-{i}', 'version': '1.0.0', 'file': 'package-lock.json'}
            for i in range(1200)
        ]
        vulns, status, msg = query_osv_batch(pkgs)
        self.assertEqual(vulns, [])
        self.assertEqual(status, 'partial')
        self.assertIn('1000', msg)
        # 1000 capped packages split into two batches of 500
        self.assertEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertLessEqual(len(call.kwargs['json']['queries']), 500)

        # Oversized OSV response (> 4 MB) fails open cleanly
        mock_post.reset_mock()
        huge_resp = MagicMock()
        huge_resp.status_code = 200
        huge_resp.headers = {'content-length': str(10 * 1024 * 1024)}
        huge_resp.iter_content.return_value = [b'x' * (4 * 1024 * 1024 + 10)]
        mock_post.return_value = huge_resp
        vulns2, status2, _ = query_osv_batch([pkgs[0]])
        self.assertEqual(vulns2, [])
        self.assertEqual(status2, 'unavailable')

    @patch('apps.security_scan.deps.get_redis', return_value=None)
    @patch('apps.security_scan.deps.requests.post')
    def test_osv_rejects_redirect_and_sanitizes_cache_key(self, mock_post, _mock_redis):
        from apps.security_scan.deps import _build_cache_key, _fetch_vuln_detail, query_osv_batch

        redir_resp = MagicMock()
        redir_resp.status_code = 302
        redir_resp.headers = {'Location': 'http://169.254.169.254/'}
        mock_post.return_value = redir_resp
        vulns, status, _ = query_osv_batch([{
            'ecosystem': 'PyPI',
            'package': 'django',
            'version': '4.2.0',
            'file': 'requirements.txt',
            'line': 1,
        }])
        self.assertEqual(vulns, [])
        self.assertEqual(status, 'unavailable')

        self.assertIsNone(_fetch_vuln_detail('../admin', 3.0))
        bad_key = _build_cache_key({'ecosystem': 'npm', 'package': 'evil:pkg*\r\n', 'version': '1.0:2'})
        self.assertEqual(bad_key.count(':'), 4)
        self.assertNotIn('\r', bad_key)
        self.assertNotIn('\n', bad_key)
        self.assertNotIn('*', bad_key)


class _NullContext:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


if __name__ == '__main__':
    unittest.main()
