# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Unit tests and benchmarks for the CodeSentinel repository dependency health analyzer
and full-file manifest parsing in ``apps.security_scan.deps``.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import time
import tracemalloc
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import requests

# Allow running directly via `python -m unittest` with `backend/` on sys.path
_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from apps.dep_health.analyzer import (  # noqa: E402
    REGISTRY_CACHE_TTL_SECONDS,
    analyze_repo_dependencies,
    select_manifest_paths,
)
from apps.security_scan.deps import parse_manifest_content  # noqa: E402


def _make_mock_response(payload: dict | None = None, *, status_error: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    if status_error is not None:
        resp.raise_for_status.side_effect = status_error
    else:
        resp.raise_for_status.return_value = None
    resp.json.return_value = payload if payload is not None else {}
    return resp


def _iso_days_ago(days: int) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days)
    return dt.isoformat().replace('+00:00', 'Z')


class ManifestDiscoveryTests(unittest.TestCase):
    """Tests for ``select_manifest_paths`` directory filtering and manifest cap."""

    def test_skips_ignored_directories_and_non_blobs(self):
        tree = [
            {'path': 'package.json', 'type': 'blob'},
            {'path': 'backend/requirements.txt', 'type': 'blob'},
            {'path': 'backend/requirements-dev.txt', 'type': 'blob'},
            {'path': 'services/api/pyproject.toml', 'type': 'blob'},
            {'path': 'services/api/poetry.lock', 'type': 'blob'},
            {'path': 'node_modules/lodash/package.json', 'type': 'blob'},
            {'path': 'frontend/node_modules/axios/package.json', 'type': 'blob'},
            {'path': 'vendor/bundle/package.json', 'type': 'blob'},
            {'path': 'dist/package.json', 'type': 'blob'},
            {'path': 'frontend/build/package-lock.json', 'type': 'blob'},
            {'path': '.venv/lib/requirements.txt', 'type': 'blob'},
            {'path': 'backend/venv/requirements.txt', 'type': 'blob'},
            {'path': 'backend/__pycache__/requirements.txt', 'type': 'blob'},
            {'path': 'packages', 'type': 'tree'},
            {'path': 'src/app.py', 'type': 'blob'},
        ]
        paths, capped = select_manifest_paths(tree, max_manifests=30)
        self.assertFalse(capped)
        self.assertEqual(paths, [
            'package.json',
            'backend/requirements.txt',
            'backend/requirements-dev.txt',
            'services/api/pyproject.toml',
            'services/api/poetry.lock',
        ])

    def test_enforces_thirty_manifest_cap(self):
        tree = [{'path': f'svc_{i}/package.json', 'type': 'blob'} for i in range(42)]
        paths, capped = select_manifest_paths(tree)
        self.assertTrue(capped)
        self.assertEqual(len(paths), 30)
        self.assertEqual(paths[0], 'svc_0/package.json')
        self.assertEqual(paths[-1], 'svc_29/package.json')


class FullManifestParsingTests(unittest.TestCase):
    """Tests for ``parse_manifest_content`` across all 5 supported formats."""

    def test_parse_package_json_all_dependency_sections_and_range_cleaning(self):
        content = json.dumps({
            'name': 'demo-app',
            'version': '1.0.0',
            'scripts': {'test': 'vitest'},
            'dependencies': {
                'lodash': '^4.17.20',
                '@babel/core': '~7.23.0',
            },
            'devDependencies': {
                'eslint': '>=8.50.0',
            },
            'peerDependencies': {
                'react': '18.2.0',
            },
            'optionalDependencies': {
                'fsevents': '^2.3.3',
            },
        }, indent=2)

        parsed = parse_manifest_content('frontend/package.json', content)
        by_pkg = {item['package']: item for item in parsed}
        self.assertEqual(len(parsed), 5)
        self.assertEqual(by_pkg['lodash']['version'], '4.17.20')
        self.assertFalse(by_pkg['lodash']['isPinned'])
        self.assertEqual(by_pkg['@babel/core']['version'], '7.23.0')
        self.assertFalse(by_pkg['@babel/core']['isPinned'])
        self.assertEqual(by_pkg['eslint']['version'], '8.50.0')
        self.assertFalse(by_pkg['eslint']['isPinned'])
        self.assertEqual(by_pkg['react']['version'], '18.2.0')
        self.assertTrue(by_pkg['react']['isPinned'])
        self.assertEqual(by_pkg['fsevents']['version'], '2.3.3')
        self.assertEqual(by_pkg['lodash']['ecosystem'], 'npm')
        self.assertEqual(by_pkg['lodash']['file'], 'frontend/package.json')
        self.assertGreater(by_pkg['lodash']['line'], 1)

    def test_parse_package_json_malformed_falls_back_to_line_parser(self):
        broken_json = '{\n  "dependencies": {\n    "axios": "^1.6.0",\n    "react": "18.2.0"\n'
        parsed = parse_manifest_content('package.json', broken_json)
        tuples = {(d['ecosystem'], d['package'], d['version']) for d in parsed}
        self.assertEqual(tuples, {('npm', 'axios', '1.6.0'), ('npm', 'react', '18.2.0')})

    def test_parse_package_lock_v2_and_v1(self):
        lock_v2 = json.dumps({
            'name': 'demo',
            'lockfileVersion': 3,
            'packages': {
                '': {'name': 'demo', 'version': '1.0.0'},
                'node_modules/lodash': {'version': '4.17.21'},
                'node_modules/@scope/pkg': {'version': '2.1.0'},
                'node_modules/a/node_modules/minimist': {'version': '1.2.8'},
            },
        }, indent=2)
        parsed_v2 = parse_manifest_content('package-lock.json', lock_v2)
        tuples_v2 = {(d['ecosystem'], d['package'], d['version'], d['isPinned']) for d in parsed_v2}
        self.assertEqual(tuples_v2, {
            ('npm', 'lodash', '4.17.21', True),
            ('npm', '@scope/pkg', '2.1.0', True),
            ('npm', 'minimist', '1.2.8', True),
        })

        lock_v1 = json.dumps({
            'name': 'legacy',
            'lockfileVersion': 1,
            'dependencies': {
                'express': {
                    'version': '4.18.2',
                    'dependencies': {
                        'qs': {'version': '6.11.0'},
                    },
                },
            },
        })
        parsed_v1 = parse_manifest_content('package-lock.json', lock_v1)
        tuples_v1 = {(d['package'], d['version']) for d in parsed_v1}
        self.assertEqual(tuples_v1, {('express', '4.18.2'), ('qs', '6.11.0')})

    def test_parse_requirements_pyproject_and_poetry_lock(self):
        req_content = (
            '# Core deps\n'
            'django==4.2.0\n'
            'requests>=2.31.0,<3.0 ; python_version >= "3.10"\n'
            'uvicorn[standard]~=0.24.0\n'
            '-r base.txt\n'
        )
        req_parsed = parse_manifest_content('requirements.txt', req_content)
        self.assertEqual(
            [(d['package'], d['version'], d['isPinned']) for d in req_parsed],
            [
                ('django', '4.2.0', True),
                ('requests', '2.31.0', False),
                ('uvicorn', '0.24.0', False),
            ],
        )

        pyproject_content = (
            '[project]\n'
            'name = "app"\n'
            'dependencies = [\n'
            '  "fastapi>=0.100.0",\n'
            '  "pydantic==2.5.0",\n'
            ']\n'
            '[project.optional-dependencies]\n'
            'dev = ["pytest>=8.0.0"]\n'
            '[tool.poetry.dependencies]\n'
            'python = "^3.11"\n'
            'httpx = "^0.27.0"\n'
        )
        pyp_parsed = parse_manifest_content('pyproject.toml', pyproject_content)
        pyp_map = {d['package']: (d['version'], d['isPinned']) for d in pyp_parsed}
        self.assertEqual(pyp_map, {
            'fastapi': ('0.100.0', False),
            'pydantic': ('2.5.0', True),
            'pytest': ('8.0.0', False),
            'httpx': ('0.27.0', False),
        })

        poetry_content = (
            '[[package]]\n'
            'name = "celery"\n'
            'version = "5.3.6"\n\n'
            '[[package]]\n'
            'name = "redis"\n'
            'version = "5.0.1"\n'
        )
        lock_parsed = parse_manifest_content('poetry.lock', poetry_content)
        self.assertEqual(
            [(d['ecosystem'], d['package'], d['version'], d['isPinned']) for d in lock_parsed],
            [
                ('PyPI', 'celery', '5.3.6', True),
                ('PyPI', 'redis', '5.0.1', True),
            ],
        )


class AnalyzerBehaviorTests(unittest.TestCase):
    """Tests for registry queries, version deltas, OSV integration, caching, and fail-open."""

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch')
    @patch('apps.dep_health.analyzer.requests.get')
    def test_full_analysis_flags_vulns_outdated_deprecated_unmaintained_license_and_sorts(
        self,
        mock_get,
        mock_osv,
        _mock_redis,
    ):
        manifests = [
            {
                'path': 'package.json',
                'content': json.dumps({
                    'dependencies': {
                        'lodash': '^4.17.20',
                        '@scope/minor-pkg': '^2.1.0',
                        'legacy-pkg': '1.0.0',
                    },
                }),
            },
            {
                'path': 'package-lock.json',
                'content': json.dumps({
                    'lockfileVersion': 3,
                    'packages': {
                        'node_modules/lodash': {'version': '4.17.20'},
                    },
                }),
            },
            {
                'path': 'requirements.txt',
                'content': (
                    'django==4.2.0\n'
                    'old-tool==1.0.0\n'
                    'clean-lib==3.0.0\n'
                ),
            },
        ]

        recent_date = _iso_days_ago(15)
        stale_date = _iso_days_ago(800)

        def fake_get(url, timeout=4.0, headers=None, **_kw):
            if url == 'https://registry.npmjs.org/lodash/latest':
                return _make_mock_response({
                    'dist-tags': {'latest': '4.17.21'},
                    'time': {'4.17.21': recent_date},
                    'versions': {'4.17.21': {'license': 'MIT'}},
                })
            if url == 'https://registry.npmjs.org/@scope%2Fminor-pkg/latest':
                return _make_mock_response({
                    'dist-tags': {'latest': '2.4.0'},
                    'time': {'2.4.0': recent_date},
                    'versions': {'2.4.0': {'license': 'Apache-2.0'}},
                })
            if url == 'https://registry.npmjs.org/legacy-pkg/latest':
                return _make_mock_response({
                    'dist-tags': {'latest': '2.0.0'},
                    'time': {'2.0.0': stale_date},
                    'deprecated': 'Use new-pkg instead',
                    'versions': {'2.0.0': {'license': ''}},
                })
            if url == 'https://pypi.org/pypi/django/json':
                return _make_mock_response({
                    'info': {'version': '5.0.0', 'license': 'BSD-3-Clause'},
                    'releases': {'5.0.0': [{'upload_time_iso_8601': recent_date}]},
                })
            if url == 'https://pypi.org/pypi/old-tool/json':
                return _make_mock_response({
                    'info': {
                        'version': '1.0.0',
                        'license': 'UNKNOWN',
                        'classifiers': ['License :: OSI Approved :: MIT License'],
                    },
                    'urls': [{'upload_time_iso_8601': stale_date}],
                })
            if url == 'https://pypi.org/pypi/clean-lib/json':
                return _make_mock_response({
                    'info': {'version': '3.0.0', 'license': 'MIT'},
                    'releases': {'3.0.0': [{'upload_time_iso_8601': recent_date}]},
                })
            raise AssertionError(f'Unexpected URL requested: {url}')

        mock_get.side_effect = fake_get
        mock_osv.return_value = (
            [
                {
                    'id': 'GHSA-1111-2222-3333',
                    'ecosystem': 'npm',
                    'package': 'lodash',
                    'version': '4.17.20',
                    'severity': 'critical',
                    'summary': 'Prototype pollution',
                    'fixedVersion': '4.17.21',
                    'aliases': ['CVE-2021-23337'],
                },
            ],
            'ok',
            None,
        )

        result = analyze_repo_dependencies(manifests)

        self.assertEqual(result['dependencyStatus'], 'ok')
        self.assertIsNone(result['dependencyMessage'])
        self.assertEqual(result['manifestsAnalyzed'], 3)
        self.assertFalse(result['budgetExceeded'])
        self.assertEqual(result['counts'], {
            'totalPackages': 6,
            'vulnerableCount': 1,
            'outdatedCount': 4,
            'deprecatedCount': 1,
            'unmaintainedCount': 2,
            'unknownLicenseCount': 1,
            'unavailableCount': 0,
        })

        by_pkg = {p['package']: p for p in result['packages']}

        # Lockfile resolved lodash with critical vuln -> highest riskRank
        self.assertEqual(result['packages'][0]['package'], 'lodash')
        self.assertEqual(by_pkg['lodash']['source'], 'lockfile')
        self.assertEqual(by_pkg['lodash']['behindType'], 'patch')
        self.assertEqual(by_pkg['lodash']['patchBehind'], 1)
        self.assertEqual(by_pkg['lodash']['suggestedUpgrade'], 'patch -> 4.17.21')
        self.assertEqual(by_pkg['lodash']['vulnerabilityCount'], 1)

        # Major behind
        self.assertEqual(by_pkg['django']['behindType'], 'major')
        self.assertEqual(by_pkg['django']['majorBehind'], 1)
        self.assertEqual(
            by_pkg['django']['suggestedUpgrade'],
            'major -> 5.0.0 (Warning: major upgrade may contain breaking changes)',
        )

        # Minor behind & scoped URL encoding verified in fake_get
        self.assertEqual(by_pkg['@scope/minor-pkg']['behindType'], 'minor')
        self.assertEqual(by_pkg['@scope/minor-pkg']['minorBehind'], 3)
        self.assertEqual(by_pkg['@scope/minor-pkg']['suggestedUpgrade'], 'minor -> 2.4.0')

        # Deprecated + unmaintained + missing license
        self.assertTrue(by_pkg['legacy-pkg']['deprecated'])
        self.assertTrue(by_pkg['legacy-pkg']['possiblyUnmaintained'])
        self.assertGreater(by_pkg['legacy-pkg']['daysSinceRelease'], 730)
        self.assertTrue(by_pkg['legacy-pkg']['licenseUnknown'])
        self.assertEqual(by_pkg['legacy-pkg']['license'], 'UNKNOWN')

        # PyPI classifier license fallback
        self.assertFalse(by_pkg['old-tool']['licenseUnknown'])
        self.assertEqual(by_pkg['old-tool']['license'], 'MIT License')
        self.assertTrue(by_pkg['old-tool']['possiblyUnmaintained'])

        # Clean up-to-date package sorted last
        self.assertEqual(by_pkg['clean-lib']['behindType'], 'up_to_date')
        self.assertEqual(by_pkg['clean-lib']['suggestedUpgrade'], 'up_to_date')
        self.assertEqual(result['packages'][-1]['package'], 'clean-lib')
        self.assertLess(result['healthScore'], 80)
        self.assertIn(result['grade'], {'C', 'D', 'F'})
        self.assertIn('CodeSentinel Dependency Health Report', result['markdownReport'])

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_partial_registry_timeout_fails_open_as_unavailable(self, mock_get, _mock_osv, _mock_redis):
        manifests = [{
            'path': 'requirements.txt',
            'content': 'requests==2.31.0\nflaky-pkg==1.0.0\n',
        }]

        def fake_get(url, timeout=4.0, headers=None, **_kw):
            if 'requests' in url:
                return _make_mock_response({
                    'info': {'version': '2.31.0', 'license': 'Apache-2.0'},
                    'urls': [{'upload_time_iso_8601': _iso_days_ago(10)}],
                })
            raise requests.Timeout('Registry timed out')

        mock_get.side_effect = fake_get
        result = analyze_repo_dependencies(manifests)

        self.assertEqual(result['dependencyStatus'], 'partial')
        self.assertEqual(result['counts']['unavailableCount'], 1)
        by_pkg = {p['package']: p for p in result['packages']}
        self.assertEqual(by_pkg['flaky-pkg']['status'], 'unavailable')
        self.assertEqual(by_pkg['flaky-pkg']['suggestedUpgrade'], 'unavailable')
        self.assertEqual(by_pkg['flaky-pkg']['behindType'], 'unknown')
        self.assertEqual(by_pkg['requests']['status'], 'ok')

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_global_budget_exceeded_stops_waiting_and_marks_unavailable(
        self,
        mock_get,
        _mock_osv,
        _mock_redis,
    ):
        manifests = [{
            'path': 'requirements.txt',
            'content': 'pkg-a==1.0.0\npkg-b==1.0.0\n',
        }]
        result = analyze_repo_dependencies(manifests, global_budget_sec=0.0)
        self.assertTrue(result['budgetExceeded'])
        self.assertEqual(result['dependencyStatus'], 'unavailable')
        self.assertEqual(result['counts']['unavailableCount'], 2)
        mock_get.assert_not_called()

    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    @patch('apps.dep_health.analyzer.get_redis')
    def test_redis_pipeline_cache_hit_miss_and_error_fail_open(
        self,
        mock_get_redis,
        mock_get,
        _mock_osv,
    ):
        manifests = [{'path': 'requirements.txt', 'content': 'django==4.2.0\n'}]
        cached_entry = json.dumps({
            'status': 'ok',
            'latestVersion': '5.1.0',
            'latestReleaseDate': _iso_days_ago(5),
            'deprecated': False,
            'license': 'BSD-3-Clause',
        })
        read_pipe = MagicMock()
        read_pipe.execute.return_value = [cached_entry]
        redis_client = MagicMock()
        redis_client.pipeline.return_value = read_pipe
        mock_get_redis.return_value = redis_client

        hit_result = analyze_repo_dependencies(manifests)
        self.assertEqual(hit_result['dependencyStatus'], 'ok')
        self.assertEqual(hit_result['packages'][0]['latestVersion'], '5.1.0')
        read_pipe.get.assert_called_once_with('dep_reg:v1:PyPI:django:4.2.0')
        mock_get.assert_not_called()

        # Verify cache miss writes with ex=86400
        miss_read_pipe = MagicMock()
        miss_read_pipe.execute.return_value = [None]
        write_pipe = MagicMock()
        write_pipe.execute.return_value = [True]
        redis_client.pipeline.side_effect = [miss_read_pipe, write_pipe]
        mock_get.return_value = _make_mock_response({
            'info': {'version': '5.1.0', 'license': 'BSD-3-Clause'},
            'releases': {'5.1.0': [{'upload_time_iso_8601': _iso_days_ago(5)}]},
        })

        miss_result = analyze_repo_dependencies(manifests)
        self.assertEqual(miss_result['packages'][0]['latestVersion'], '5.1.0')
        self.assertEqual(write_pipe.set.call_count, 1)
        args, kwargs = write_pipe.set.call_args
        self.assertEqual(args[0], 'dep_reg:v1:PyPI:django:4.2.0')
        self.assertEqual(kwargs['ex'], REGISTRY_CACHE_TTL_SECONDS)
        self.assertEqual(kwargs['ex'], 86400)

        # Verify Redis exception fails open cleanly
        mock_get_redis.side_effect = RuntimeError('Redis connection refused')
        fail_open_result = analyze_repo_dependencies(manifests)
        self.assertEqual(fail_open_result['dependencyStatus'], 'ok')
        self.assertEqual(fail_open_result['packages'][0]['latestVersion'], '5.1.0')

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'unavailable', 'Dependency check unavailable'))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_osv_unavailable_preserves_registry_metadata_and_npm_version_deprecated(
        self,
        mock_get,
        _mock_osv,
        _mock_redis,
    ):
        manifests = [
            {
                'path': 'pyproject.toml',
                'content': '[project]\ndependencies = ["httpx>=0.25.0"]\n',
            },
            {
                'path': 'poetry.lock',
                'content': '[[package]]\nname = "httpx"\nversion = "0.26.0"\n',
            },
            {
                'path': 'package.json',
                'content': json.dumps({'dependencies': {'old-npm': '1.0.0'}}),
            },
        ]

        def fake_get(url, timeout=4.0, headers=None, **_kw):
            hostname = (urlparse(url).hostname or '').lower()
            if hostname == 'pypi.org' or hostname.endswith('.pypi.org'):
                return _make_mock_response({
                    'info': {'version': '0.27.0', 'license': 'BSD-3-Clause'},
                    'releases': {'0.27.0': [{'upload_time_iso_8601': _iso_days_ago(20)}]},
                })
            return _make_mock_response({
                'dist-tags': {'latest': '1.0.0'},
                'time': {'1.0.0': _iso_days_ago(40)},
                'versions': {
                    '1.0.0': {
                        'deprecated': 'Package is deprecated',
                        'license': {'type': 'MIT'},
                    },
                },
            })

        mock_get.side_effect = fake_get
        result = analyze_repo_dependencies(manifests)

        self.assertEqual(result['dependencyStatus'], 'unavailable')
        self.assertEqual(result['dependencyMessage'], 'Dependency check unavailable')
        by_pkg = {p['package']: p for p in result['packages']}
        self.assertEqual(by_pkg['httpx']['version'], '0.26.0')
        self.assertEqual(by_pkg['httpx']['source'], 'lockfile')
        self.assertEqual(by_pkg['httpx']['behindType'], 'minor')
        self.assertTrue(by_pkg['old-npm']['deprecated'])
        self.assertEqual(by_pkg['old-npm']['license'], 'MIT')

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_150_package_cap_and_benchmark(self, mock_get, mock_osv, _mock_redis):
        # 200 unique packages across package.json + requirements.txt
        npm_deps = {f'npm-pkg-{i}': '^1.0.0' for i in range(100)}
        pypi_lines = '\n'.join(f'pypi-pkg-{i}==1.0.0' for i in range(100))
        manifests = [
            {'path': 'package.json', 'content': json.dumps({'dependencies': npm_deps})},
            {'path': 'requirements.txt', 'content': pypi_lines},
        ]

        recent_date = _iso_days_ago(30)

        def fake_get(url, timeout=4.0, headers=None, **_kw):
            hostname = (urlparse(url).hostname or '').lower()
            if hostname == 'registry.npmjs.org':
                return _make_mock_response({
                    'dist-tags': {'latest': '1.0.0'},
                    'time': {'1.0.0': recent_date},
                    'versions': {'1.0.0': {'license': 'MIT'}},
                })
            return _make_mock_response({
                'info': {'version': '1.0.0', 'license': 'MIT'},
                'releases': {'1.0.0': [{'upload_time_iso_8601': recent_date}]},
            })

        mock_get.side_effect = fake_get

        tracemalloc.start()
        t0 = time.perf_counter()
        result = analyze_repo_dependencies(manifests, max_packages=150, global_budget_sec=25.0)
        elapsed_sec = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertTrue(result['packagesCapped'])
        self.assertIn('150', result['capNotice'])
        self.assertIn('200', result['capNotice'])
        self.assertEqual(result['counts']['totalPackages'], 150)
        self.assertEqual(len(result['packages']), 150)
        self.assertEqual(mock_get.call_count, 150)
        self.assertEqual(len(mock_osv.call_args[0][0]), 150)
        self.assertFalse(result['budgetExceeded'])
        self.assertEqual(result['healthScore'], 100)
        self.assertEqual(result['grade'], 'A')
        self.assertLess(elapsed_sec, 5.0)
        self.assertGreater(peak_bytes, 0)

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_slim_npm_latest_payload_oversized_cap_and_429_degrade_cleanly(
        self,
        mock_get,
        _mock_osv,
        _mock_redis,
    ):
        manifests = [{
            'path': 'package.json',
            'content': json.dumps({
                'dependencies': {
                    'vite': '^5.0.0',
                    'huge-pkg': '1.0.0',
                    'throttled-pkg': '1.0.0',
                },
            }),
        }]

        def fake_get(url, timeout=4.0, headers=None, **_kw):
            if url.endswith('/vite/latest'):
                resp = MagicMock()
                resp.raise_for_status.return_value = None
                resp.headers = {'last-modified': 'Wed, 04 Dec 2024 12:00:00 GMT'}
                body = json.dumps({'name': 'vite', 'version': '6.0.0', 'license': 'MIT'}).encode('utf-8')
                resp.iter_content.return_value = [body]
                return resp
            if url.endswith('/huge-pkg/latest'):
                resp = MagicMock()
                resp.raise_for_status.return_value = None
                resp.headers = {'content-length': str(20 * 1024 * 1024)}
                resp.iter_content.return_value = []
                return resp
            resp = MagicMock()
            resp.raise_for_status.side_effect = requests.HTTPError('429 Too Many Requests')
            resp.headers = {}
            resp.iter_content.return_value = []
            return resp

        mock_get.side_effect = fake_get
        progress_events = []
        res = analyze_repo_dependencies(
            manifests,
            progress_cb=lambda pct, st, msg: progress_events.append((pct, st, msg)),
        )

        self.assertEqual(res['dependencyStatus'], 'partial')
        self.assertTrue(res['partial'])
        by_pkg = {p['package']: p for p in res['packages']}
        self.assertEqual(by_pkg['vite']['status'], 'ok')
        self.assertEqual(by_pkg['vite']['latestVersion'], '6.0.0')
        self.assertEqual(by_pkg['vite']['behindType'], 'major')
        self.assertEqual(by_pkg['vite']['license'], 'MIT')
        self.assertIsNotNone(by_pkg['vite']['latestReleaseDate'])
        self.assertEqual(by_pkg['huge-pkg']['status'], 'unavailable')
        self.assertEqual(by_pkg['throttled-pkg']['status'], 'unavailable')
        self.assertTrue(any('Checking' in msg for _, _, msg in progress_events))

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_empty_repo_and_lockfile_only_repo_and_partial_budget_exceeded(
        self,
        mock_get,
        _mock_osv,
        _mock_redis,
    ):
        empty_res = analyze_repo_dependencies([])
        self.assertEqual(empty_res['healthScore'], 100)
        self.assertEqual(empty_res['grade'], 'A')
        self.assertEqual(empty_res['counts']['totalPackages'], 0)
        self.assertFalse(empty_res['partial'])
        self.assertIn('No supported dependency manifests', empty_res['markdownReport'])

        mock_get.return_value = _make_mock_response({
            'version': '4.17.21',
            'license': 'MIT',
        })
        lock_only = analyze_repo_dependencies([{
            'path': 'package-lock.json',
            'content': json.dumps({
                'lockfileVersion': 3,
                'packages': {'node_modules/lodash': {'version': '4.17.20'}},
            }),
        }])
        self.assertEqual(lock_only['counts']['totalPackages'], 1)
        self.assertEqual(lock_only['packages'][0]['source'], 'lockfile')
        self.assertEqual(lock_only['packages'][0]['latestVersion'], '4.17.21')

        partial_res = analyze_repo_dependencies(
            [{'path': 'requirements.txt', 'content': 'pkg-a==1.0.0\npkg-b==1.0.0\n'}],
            global_budget_sec=0.0,
        )
        self.assertTrue(partial_res['budgetExceeded'])
        self.assertTrue(partial_res['partial'])
        self.assertIn('Scanned 0 of 2 packages', partial_res['partialMessage'])

    @patch('apps.dep_health.analyzer.get_redis', return_value=None)
    @patch('apps.dep_health.analyzer.query_osv_batch', return_value=([], 'ok', None))
    @patch('apps.dep_health.analyzer.requests.get')
    def test_registry_rejects_redirect_invalid_package_and_sanitizes_cache_key(self, mock_get, _mock_osv, _mock_redis):
        from apps.dep_health.analyzer import _build_registry_cache_key, _fetch_npm_metadata

        redir_resp = MagicMock()
        redir_resp.status_code = 302
        redir_resp.headers = {'Location': 'http://127.0.0.1/'}
        mock_get.return_value = redir_resp
        self.assertIsNone(_fetch_npm_metadata('lodash', '4.17.20', 2.0))

        mock_get.reset_mock()
        self.assertIsNone(_fetch_npm_metadata('../evil', '1.0.0', 2.0))
        mock_get.assert_not_called()

        bad_key = _build_registry_cache_key({'ecosystem': 'npm', 'package': 'bad:pkg*\r\n', 'version': '1.0:0'})
        self.assertEqual(bad_key.count(':'), 4)
        self.assertNotIn('\r', bad_key)
        self.assertNotIn('\n', bad_key)
        self.assertNotIn('*', bad_key)


if __name__ == '__main__':
    unittest.main()
