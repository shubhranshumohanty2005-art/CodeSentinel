# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Unit tests and performance benchmarks for the CodeSentinel PR coverage gap analyzer.
"""
import json
import os
import sys
import time
import tracemalloc
import unittest

# Allow running directly via `python -m unittest` with `backend/` on sys.path
_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from apps.coverage_gap.analyzer import (  # noqa: E402
    analyze_pr_coverage_gaps,
    is_test_file,
    should_skip_source_file,
)


def _make_diff(
    file_path: str,
    added_lines: list[str],
    *,
    start_line: int = 1,
    context_before: list[str] | None = None,
    context_after: list[str] | None = None,
    removed_lines: list[str] | None = None,
    hunk_context: str = '',
) -> str:
    """Build a valid unified diff string for a single file."""
    ctx_before = context_before or []
    ctx_after = context_after or []
    rem = removed_lines or []
    old_count = len(ctx_before) + len(ctx_after) + len(rem)
    new_count = len(ctx_before) + len(ctx_after) + len(added_lines)
    header_suffix = f' {hunk_context}' if hunk_context else ''
    lines = [
        f'diff --git a/{file_path} b/{file_path}',
        f'--- a/{file_path}',
        f'+++ b/{file_path}',
        f'@@ -{start_line},{old_count} +{start_line},{new_count} @@{header_suffix}',
    ]
    for line in ctx_before:
        lines.append(f' {line}')
    for line in rem:
        lines.append(f'-{line}')
    for line in added_lines:
        lines.append(f'+{line}')
    for line in ctx_after:
        lines.append(f' {line}')
    return '\n'.join(lines) + '\n'


class PythonExtractionTests(unittest.TestCase):
    """Tests for Python function/method extraction and scope tracking."""

    def test_extracts_top_level_async_and_class_methods(self):
        diff = _make_diff(
            'backend/apps/orders/services.py',
            [
                'def calculate_total(items):',
                '    return sum(items)',
                '',
                'async def fetch_rates(currency):',
                '    return await requests.get(currency)',
                '',
                'class OrderService:',
                '    def create_order(self, data):',
                '        return data',
                '',
                '    def _validate_internal(self, data):',
                '        return bool(data)',
            ],
            start_line=1,
        )
        result = analyze_pr_coverage_gaps(diff)
        self.assertEqual(result['totalFunctions'], 4)
        self.assertEqual(result['filesScanned'], 1)
        self.assertEqual(result['filesSkipped'], 0)

        by_qname = {f['qualifiedName']: f for f in result['functions']}
        self.assertIn('calculate_total', by_qname)
        self.assertIn('fetch_rates', by_qname)
        self.assertIn('OrderService.create_order', by_qname)
        self.assertIn('OrderService._validate_internal', by_qname)

        self.assertEqual(by_qname['calculate_total']['line'], 1)
        self.assertEqual(by_qname['calculate_total']['language'], 'python')
        self.assertTrue(by_qname['calculate_total']['isPublic'])

        self.assertEqual(by_qname['fetch_rates']['line'], 4)
        self.assertTrue(by_qname['fetch_rates']['isPublic'])

        self.assertEqual(by_qname['OrderService.create_order']['name'], 'create_order')
        self.assertEqual(by_qname['OrderService.create_order']['line'], 8)
        self.assertTrue(by_qname['OrderService.create_order']['isPublic'])

        self.assertEqual(by_qname['OrderService._validate_internal']['line'], 11)
        self.assertFalse(by_qname['OrderService._validate_internal']['isPublic'])

    def test_extracts_modified_function_via_hunk_context_and_ignores_untouched_context(self):
        diff = _make_diff(
            'backend/apps/orders/billing.py',
            [
                '    if amount <= 0:',
                '        raise ValueError("bad amount")',
            ],
            start_line=42,
            context_before=['    fee = 5'],
            context_after=['    return amount + fee'],
            hunk_context='def apply_fee(amount):',
        ) + _make_diff(
            'backend/apps/orders/other.py',
            ['    x = 1'],
            start_line=10,
            context_before=['def untouched():', '    pass', '', 'def modified_fn():'],
        )
        result = analyze_pr_coverage_gaps(diff)
        names = [f['name'] for f in result['functions']]
        self.assertEqual(names, ['apply_fee', 'modified_fn'])
        self.assertIn('Handles errors', result['functions'][0]['hints'])
        self.assertEqual(result['functions'][1]['line'], 13)

    def test_multiline_python_signature_handled_cleanly(self):
        diff = _make_diff(
            'backend/apps/orders/builder.py',
            [
                'def build_invoice(',
                '    order_id: str,',
                '    include_tax: bool = True,',
                ') -> dict:',
                '    if include_tax:',
                '        return {"id": order_id, "tax": 10}',
                '    else:',
                '        return {"id": order_id, "tax": 0}',
            ],
            start_line=5,
        )
        result = analyze_pr_coverage_gaps(diff)
        self.assertEqual(result['totalFunctions'], 1)
        fn = result['functions'][0]
        self.assertEqual(fn['name'], 'build_invoice')
        self.assertEqual(fn['line'], 5)
        self.assertIn('Many branches', fn['hints'])


class JsTsExtractionTests(unittest.TestCase):
    """Tests for JS/TS function, arrow, React component/hook, and class method extraction."""

    def test_extracts_functions_arrows_hooks_components_and_methods(self):
        diff = _make_diff(
            'frontend/src/components/UserPanel.tsx',
            [
                'export function formatUserName(first: string, last: string): string {',
                '  return `${first} ${last}`;',
                '}',
                '',
                'export default function UserPanel({ userId }: Props) {',
                '  if (!userId) {',
                '    return null;',
                '  }',
                '  return <div />;',
                '}',
                '',
                'export const useUserData = (id: string) => {',
                '  return fetch(`/api/users/${id}`);',
                '};',
                '',
                'const _normalizeLocal = (val: string) => val.trim();',
                '',
                'class PanelController {',
                '  async handleClick(event: MouseEvent) {',
                '    if (event) {',
                '      await axios.post("/api/click");',
                '    }',
                '  }',
                '',
                '  render() {',
                '    return null;',
                '  }',
                '',
                '  private _resetState() {',
                '    return;',
                '  }',
                '}',
            ],
            start_line=1,
        )
        result = analyze_pr_coverage_gaps(diff)
        by_qname = {f['qualifiedName']: f for f in result['functions']}

        self.assertIn('formatUserName', by_qname)
        self.assertIn('UserPanel', by_qname)
        self.assertIn('useUserData', by_qname)
        self.assertIn('_normalizeLocal', by_qname)
        self.assertIn('PanelController.handleClick', by_qname)
        self.assertIn('PanelController.render', by_qname)
        self.assertIn('PanelController._resetState', by_qname)
        self.assertEqual(result['totalFunctions'], 7)

        self.assertTrue(by_qname['formatUserName']['isPublic'])
        self.assertTrue(by_qname['UserPanel']['isPublic'])
        self.assertTrue(by_qname['useUserData']['isPublic'])
        self.assertIn('Touches I/O', by_qname['useUserData']['hints'])
        self.assertFalse(by_qname['_normalizeLocal']['isPublic'])
        self.assertTrue(by_qname['PanelController.handleClick']['isPublic'])
        self.assertIn('Touches I/O', by_qname['PanelController.handleClick']['hints'])
        self.assertFalse(by_qname['PanelController._resetState']['isPublic'])

    def test_ignores_control_flow_blocks_and_handles_jsx_paren_arrow(self):
        diff = _make_diff(
            'frontend/src/components/Badge.jsx',
            [
                'export const Badge = ({ label }) => (',
                '  <span>{label}</span>',
                ');',
                '',
                'export function processItems(items) {',
                '  for (const item of items) {',
                '    if (item.active) {',
                '      switch (item.kind) {',
                '        case "a":',
                '          break;',
                '      }',
                '    }',
                '  }',
                '}',
            ],
            start_line=1,
        )
        result = analyze_pr_coverage_gaps(diff)
        names = [f['name'] for f in result['functions']]
        self.assertEqual(names, ['Badge', 'processItems'])
        self.assertIn('Many branches', result['functions'][1]['hints'])


class FileFilteringTests(unittest.TestCase):
    """Tests for skipping migrations, .d.ts, config, generated/vendored, and test files."""

    def test_skips_generated_vendored_config_migrations_dts_and_test_files(self):
        skipped_paths = [
            'node_modules/lodash/index.js',
            'frontend/dist/app.js',
            'frontend/build/main.ts',
            'backend/vendor/sdk.py',
            'backend/apps/orders/migrations/0001_initial.py',
            'frontend/src/types/global.d.ts',
            'frontend/dist/bundle.min.js',
            'frontend/dist/styles.min.css',
            'frontend/vite.config.ts',
            'frontend/tailwind.config.js',
            'frontend/postcss.config.mjs',
            'frontend/eslint.config.js',
            'frontend/jest.config.cjs',
            'package-lock.json',
            'poetry.lock',
        ]
        diff_parts = [
            _make_diff(path, ['def should_not_extract():', '    return 1'])
            for path in skipped_paths
        ]
        # Add test files (should NOT be extracted as source functions)
        diff_parts.extend([
            _make_diff('backend/apps/orders/test_services.py', ['def test_something():', '    assert True']),
            _make_diff('backend/apps/orders/services_test.py', ['def test_other():', '    assert True']),
            _make_diff('backend/tests/helper_data.py', ['def make_fixture():', '    return {}']),
            _make_diff('frontend/src/components/App.test.jsx', ['export function testHelper() {}']),
            _make_diff('frontend/src/components/App.spec.ts', ['export const specFn = () => 1;']),
            _make_diff('frontend/src/__tests__/helper.mjs', ['export function mockSetup() {}']),
        ])
        # Add one real source file
        diff_parts.append(_make_diff('backend/apps/orders/core.py', ['def real_func():', '    return 42']))

        result = analyze_pr_coverage_gaps(''.join(diff_parts))
        self.assertEqual(result['filesScanned'], 1)
        self.assertEqual(result['filesSkipped'], len(skipped_paths))
        self.assertEqual([f['name'] for f in result['functions']], ['real_func'])

    def test_is_test_file_and_should_skip_source_file_helpers(self):
        self.assertTrue(is_test_file('tests/test_api.py'))
        self.assertTrue(is_test_file('pkg/foo_test.py'))
        self.assertTrue(is_test_file('src/test/utils.js'))
        self.assertTrue(is_test_file('src/Button.test.tsx'))
        self.assertTrue(is_test_file('src/Button.spec.mjs'))
        self.assertTrue(is_test_file('src/__tests__/Button.jsx'))
        self.assertFalse(is_test_file('src/Button.jsx'))
        self.assertFalse(is_test_file('node_modules/pkg/test/index.js'))

        self.assertTrue(should_skip_source_file('backend/app/migrations/0002_auto.py'))
        self.assertTrue(should_skip_source_file('src/env.d.ts'))
        self.assertTrue(should_skip_source_file('vite.config.mts'))
        self.assertTrue(should_skip_source_file('logo.png'))
        self.assertFalse(should_skip_source_file('backend/apps/core/utils.py'))


class TestMatchingAndScoringTests(unittest.TestCase):
    """Tests for PR/repo test matching, 10-file fetch cap, risk hints, gapScore, and redaction."""

    def test_covered_possibly_covered_and_uncovered_from_pr_and_repo_tests(self):
        source_diff = (
            _make_diff(
                'backend/apps/billing/invoice.py',
                [
                    'def generate_invoice(order):',
                    '    return db.save(order)',
                    '',
                    'def archive_invoice(order):',
                    '    return True',
                ],
            )
            + _make_diff(
                'frontend/src/components/Widget.jsx',
                [
                    'export function Widget() {',
                    '  return <div />;',
                    '}',
                    '',
                    'export function WidgetHelper() {',
                    '  return 1;',
                    '}',
                ],
            )
            + _make_diff(
                'backend/apps/orphan/orphan_mod.py',
                [
                    'def unverified_task():',
                    '    return subprocess.run(["ls"])',
                ],
            )
            + _make_diff(
                'backend/apps/billing/test_invoice.py',
                [
                    'def test_generate():',
                    '    assert generate_invoice({"id": 1})',
                ],
            )
        )

        repo_tree = [
            {'path': 'frontend/src/components/__tests__/Widget.test.jsx', 'type': 'blob'},
            {'path': 'backend/apps/billing/invoice.py', 'type': 'blob'},
        ]
        repo_contents = {
            'frontend/src/components/__tests__/Widget.test.jsx': (
                'import { Widget } from "../Widget";\n'
                'test("renders Widget", () => { expect(Widget).toBeDefined(); });\n'
            ),
        }

        result = analyze_pr_coverage_gaps(
            source_diff,
            repo_tree_entries=repo_tree,
            fetch_file_fn=lambda path: repo_contents.get(path),
        )

        by_name = {f['name']: f for f in result['functions']}
        self.assertEqual(by_name['generate_invoice']['coverageStatus'], 'Covered')
        self.assertEqual(by_name['archive_invoice']['coverageStatus'], 'Possibly covered')
        self.assertEqual(by_name['Widget']['coverageStatus'], 'Covered')
        self.assertEqual(by_name['WidgetHelper']['coverageStatus'], 'Possibly covered')
        self.assertEqual(by_name['unverified_task']['coverageStatus'], 'Uncovered')

        self.assertEqual(result['coveredCount'], 2)
        self.assertEqual(result['possiblyCoveredCount'], 2)
        self.assertEqual(result['uncoveredCount'], 1)
        self.assertEqual(result['repoTestFilesChecked'], 1)
        self.assertEqual(len(result['uncoveredFunctions']), 1)

    def test_word_boundary_prevents_substring_false_coverage(self):
        diff = _make_diff(
            'backend/apps/core/saver.py',
            ['def save():', '    return True'],
        ) + _make_diff(
            'backend/apps/core/test_saver.py',
            ['def test_bulk():', '    save_all()'],
        )
        result = analyze_pr_coverage_gaps(diff)
        fn = result['functions'][0]
        # save_all does not match \bsave\b, but test_saver.py exists for saver.py -> Possibly covered
        self.assertEqual(fn['coverageStatus'], 'Possibly covered')

    def test_repo_test_file_fetch_capped_at_10(self):
        diff = _make_diff(
            'backend/apps/orders/processor.py',
            ['def process_order():', '    return True'],
        )
        repo_tree = [
            {'path': f'backend/apps/orders/tests/test_processor_{i:02d}.py', 'type': 'blob'}
            for i in range(15)
        ]
        fetched_calls: list[str] = []

        def fake_fetch(path: str) -> str:
            fetched_calls.append(path)
            return 'def test_placeholder(): assert True\n'

        result = analyze_pr_coverage_gaps(
            diff,
            repo_tree_entries=repo_tree,
            fetch_file_fn=fake_fetch,
        )
        self.assertEqual(len(fetched_calls), 10)
        self.assertEqual(result['repoTestFilesChecked'], 10)
        self.assertEqual(result['functions'][0]['coverageStatus'], 'Possibly covered')

    def test_risk_hints_and_gap_score_ordering(self):
        risky_diff = _make_diff(
            'backend/apps/payments/gateway.py',
            [
                'def charge_card(user_id, amount):',
                '    try:',
                '        if amount <= 0:',
                '            raise ValueError("invalid")',
                '        elif amount > 1000:',
                '            return requests.post("https://pay.example.com")',
                '        return db.save(user_id)',
                '    except Exception:',
                '        raise',
            ],
        ) + _make_diff(
            'backend/apps/payments/formatting.py',
            [
                'def _format_cents(val):',
                '    return str(val)',
            ],
        ) + _make_diff(
            'backend/apps/payments/test_formatting.py',
            ['def test_fmt():', '    assert _format_cents(10) == "10"'],
        )
        res_risky_uncovered = analyze_pr_coverage_gaps(risky_diff)
        by_name = {f['name']: f for f in res_risky_uncovered['functions']}
        self.assertEqual(
            set(by_name['charge_card']['hints']),
            {'Public / exported', 'Many branches', 'Touches I/O', 'Handles errors'},
        )
        self.assertEqual(by_name['_format_cents']['hints'], [])
        self.assertEqual(by_name['_format_cents']['coverageStatus'], 'Covered')
        self.assertEqual(by_name['charge_card']['coverageStatus'], 'Uncovered')
        # Risky uncovered (weight 3.0) vs simple covered (weight 1.0) -> gapScore = 75
        self.assertEqual(res_risky_uncovered['gapScore'], 75)
        self.assertEqual(res_risky_uncovered['coverageVerdict'], 'High Gap')

        # Reverse: risky covered, simple uncovered -> lower gapScore (25)
        safe_diff = _make_diff(
            'backend/apps/payments/gateway.py',
            [
                'def charge_card(user_id, amount):',
                '    try:',
                '        if amount <= 0:',
                '            raise ValueError("invalid")',
                '        elif amount > 1000:',
                '            return requests.post("https://pay.example.com")',
                '        return db.save(user_id)',
                '    except Exception:',
                '        raise',
            ],
        ) + _make_diff(
            'backend/apps/payments/formatting.py',
            [
                'def _format_cents(val):',
                '    return str(val)',
            ],
        ) + _make_diff(
            'backend/apps/payments/test_gateway.py',
            ['def test_charge():', '    charge_card("u1", 50)'],
        )
        res_simple_uncovered = analyze_pr_coverage_gaps(safe_diff)
        self.assertEqual(res_simple_uncovered['gapScore'], 25)
        self.assertEqual(res_simple_uncovered['coverageVerdict'], 'Partial Coverage')

    def test_secrets_redacted_in_snippets_and_markdown_report(self):
        raw_aws = 'AKIA' + 'Z7X9Q2M4P8R6T1W3'
        raw_gh = 'ghp_' + '9xK2mP7vL4qR8zW3nB6yT1cU5jF0hD3a'
        raw_pwd = 'SuperSecretDbPass!99'
        diff = _make_diff(
            'backend/apps/auth/login.py',
            [
                'def connect_service():',
                f'    aws_id = "{raw_aws}"',
                f'    gh_tok = "{raw_gh}"',
                f'    password = "{raw_pwd}"',
                '    return aws_id, gh_tok, password',
            ],
        )
        result = analyze_pr_coverage_gaps(diff)
        serialized = json.dumps(result)
        for secret in (raw_aws, raw_gh, raw_pwd):
            self.assertNotIn(secret, serialized)
            self.assertNotIn(secret, result['markdownReport'])
        self.assertIn('***', result['functions'][0]['snippet'])


class PerformanceAndBudgetTests(unittest.TestCase):
    """Performance and resource limit tests for large PR diffs."""

    def test_large_diff_10000_added_lines_under_time_budget_and_truncates_cleanly(self):
        blocks = []
        # 2,000 functions * 5 lines = 10,000 added lines across 20 files
        for file_idx in range(20):
            lines: list[str] = []
            for fn_idx in range(100):
                lines.extend([
                    f'def handler_{file_idx}_{fn_idx}(payload):',
                    '    if not payload:',
                    '        return None',
                    '    value = payload.get("id")',
                    '    return value',
                ])
            blocks.append(_make_diff(f'backend/apps/bulk/mod_{file_idx}.py', lines))
        large_diff = ''.join(blocks)
        self.assertGreaterEqual(large_diff.count('\n+def '), 2000)

        tracemalloc.start()
        t0 = time.monotonic()
        result = analyze_pr_coverage_gaps(large_diff)
        elapsed = time.monotonic() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertLess(elapsed, 2.0, f'Large diff took {elapsed:.3f}s (>= 2.0s budget)')
        self.assertLess(peak_bytes, 50 * 1024 * 1024)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['totalFunctions'], 100)
        self.assertLessEqual(result['filesScanned'], 50)

    def test_max_files_cap_truncates_cleanly(self):
        diff = ''.join(
            _make_diff(f'backend/apps/many/file_{i}.py', [f'def fn_{i}():', '    return 1'])
            for i in range(60)
        )
        result = analyze_pr_coverage_gaps(diff)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['filesScanned'], 50)
        self.assertEqual(result['totalFunctions'], 50)
        self.assertEqual(result['filesSkipped'], 10)

    def test_fast_token_matching_with_500_functions_and_huge_repo_test_files(self):
        lines = []
        for idx in range(500):
            lines.extend([f'def compute_item_{idx}(val):', '    return val + 1'])
        diff = _make_diff('backend/apps/bulk/math_ops.py', lines)

        repo_tree = [{'path': f'backend/apps/bulk/tests/test_math_ops_{i:02d}.py', 'type': 'blob'} for i in range(10)]
        huge_test_content = 'def test_existing():\n    compute_item_0(1)\n' + ('# pad line\n' * 60000)

        t0 = time.monotonic()
        result = analyze_pr_coverage_gaps(
            diff,
            repo_tree_entries=repo_tree,
            fetch_file_fn=lambda _path: huge_test_content,
        )
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 2.0, f'Fast token matching took {elapsed:.3f}s')
        self.assertEqual(result['totalFunctions'], 100)
        covered_names = {f['name'] for f in result['functions'] if f['coverageStatus'] == 'Covered'}
        self.assertIn('compute_item_0', covered_names)
