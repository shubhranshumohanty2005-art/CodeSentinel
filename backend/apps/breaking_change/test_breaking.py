# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Unit tests and performance benchmarks for the CodeSentinel breaking-change detector.
"""
import json
import os
import sys
import time
import tracemalloc
import unittest
from unittest.mock import MagicMock

# Allow running directly via `python -m unittest` with `backend/` on sys.path
_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from apps.breaking_change.analyzer import analyze_pr_breaking_changes  # noqa: E402


def _make_diff(
    file_path: str,
    removed_lines: list[str] | None = None,
    added_lines: list[str] | None = None,
    *,
    start_line: int = 1,
    context_before: list[str] | None = None,
    context_after: list[str] | None = None,
    header_context: str = '',
) -> str:
    """Build a valid unified diff string for a single file."""
    ctx_b = context_before or []
    ctx_a = context_after or []
    rem = removed_lines or []
    add = added_lines or []
    old_count = len(ctx_b) + len(rem) + len(ctx_a)
    new_count = len(ctx_b) + len(add) + len(ctx_a)
    ctx_suffix = f' {header_context}' if header_context else ''
    lines = [
        f'diff --git a/{file_path} b/{file_path}',
        f'--- a/{file_path}',
        f'+++ b/{file_path}',
        f'@@ -{start_line},{old_count} +{start_line},{new_count} @@{ctx_suffix}',
    ]
    for line in ctx_b:
        lines.append(f' {line}')
    for line in rem:
        lines.append(f'-{line}')
    for line in add:
        lines.append(f'+{line}')
    for line in ctx_a:
        lines.append(f' {line}')
    return '\n'.join(lines) + '\n'


class SymbolAndSignatureTests(unittest.TestCase):
    """Tests for Category A: Python & JS/TS symbols, signatures, and return payloads."""

    def test_python_removed_and_renamed_symbols(self):
        diff = _make_diff(
            'backend/utils.py',
            removed_lines=[
                'MAX_RETRIES = 3',
                'class LegacyHelper:',
                '    pass',
                'def compute_tax(amount):',
                '    return amount * 0.1',
            ],
            added_lines=[
                'def calculate_tax(amount):',
                '    return amount * 0.1',
            ],
        )
        res = analyze_pr_breaking_changes(diff)
        titles = [f['title'] for f in res['findings']]
        self.assertEqual(res['verdict'], 'Review')
        self.assertEqual(res['riskyCount'], 3)
        self.assertTrue(any('MAX_RETRIES' in t for t in titles))
        self.assertTrue(any('LegacyHelper' in t for t in titles))
        self.assertTrue(any("Renamed public function 'compute_tax' -> 'calculate_tax'" in t for t in titles))

    def test_js_ts_exported_symbols_removed(self):
        diff = _make_diff(
            'frontend/src/api.ts',
            removed_lines=[
                'export function fetchOrders(userId: string) {',
                '  return [];',
                '}',
                'export class OrderClient {}',
                'export const API_VERSION = "v1";',
            ],
        )
        res = analyze_pr_breaking_changes(diff)
        symbols = {f['symbol'] for f in res['findings']}
        self.assertEqual(symbols, {'fetchOrders', 'OrderClient', 'API_VERSION'})
        self.assertEqual(res['verdict'], 'Review')

    def test_signature_changes_all_variants(self):
        diff = _make_diff(
            'backend/billing.py',
            removed_lines=[
                'def charge_card(user_id, amount, currency="USD", retry=True, legacy_flag=False):',
                '    pass',
                'def notify_user(user_id, channel="email"):',
                '    pass',
            ],
            added_lines=[
                'def charge_card(amount, user_id, currency, retry=False, idempotency_key=None):',
                '    pass',
                'def notify_user(user_id, template_id, channel="email"):',
                '    pass',
            ],
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = {f['ruleId'] for f in res['findings']}
        self.assertEqual(res['verdict'], 'Likely breaking')
        self.assertIn('removed_parameter', rule_ids)
        self.assertIn('reordered_parameters', rule_ids)
        self.assertIn('parameter_became_required', rule_ids)
        self.assertIn('changed_default_value', rule_ids)
        self.assertIn('added_required_parameter', rule_ids)
        self.assertIn('added_optional_parameter', rule_ids)

    def test_multiline_ts_signature_and_removed_return_keys(self):
        diff = _make_diff(
            'frontend/src/pricing.ts',
            removed_lines=[
                'export function buildQuote(',
                '  plan: string,',
                '  seats?: number,',
                ') {',
                '  return { plan, total: 100, currency: "USD" };',
                '}',
            ],
            added_lines=[
                'export function buildQuote(',
                '  plan: string,',
                '  seats: number,',
                ') {',
                '  return { plan, total: 100 };',
                '}',
            ],
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = {f['ruleId'] for f in res['findings']}
        self.assertIn('parameter_became_required', rule_ids)
        self.assertIn('removed_return_keys', rule_ids)
        ret_finding = next(f for f in res['findings'] if f['ruleId'] == 'removed_return_keys')
        self.assertIn('currency', ret_finding['title'])


class HttpApiTests(unittest.TestCase):
    """Tests for Category B: HTTP routes, methods, serializers, and response schemas."""

    def test_django_and_fastapi_route_removals_and_method_changes(self):
        diff = (
            _make_diff(
                'backend/urls.py',
                removed_lines=[
                    "path('v1/orders/', orders_list),",
                    "re_path(r'^v1/legacy/$', legacy_view),",
                ],
                added_lines=[
                    "path('v2/orders/', orders_list),",
                ],
            )
            + _make_diff(
                'backend/router.py',
                removed_lines=[
                    "@router.get('/items')",
                    "@app.route('/ping', methods=['GET', 'HEAD'])",
                ],
                added_lines=[
                    "@router.post('/items')",
                    "@app.route('/ping', methods=['POST'])",
                ],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = [f['ruleId'] for f in res['findings']]
        self.assertEqual(res['verdict'], 'Likely breaking')
        self.assertIn('renamed_http_route', rule_ids)
        self.assertIn('removed_http_route', rule_ids)
        self.assertGreaterEqual(rule_ids.count('changed_http_method'), 2)

    def test_express_route_and_serializer_and_ts_interface_fields(self):
        diff = (
            _make_diff(
                'backend/serializers.py',
                removed_lines=["        fields = ('id', 'email', 'role')"],
                added_lines=["        fields = ('id', 'email')"],
            )
            + _make_diff(
                'frontend/src/routes.ts',
                removed_lines=[
                    "router.get('/api/users', listUsers);",
                    'export interface UserResponse {',
                    '  id: string;',
                    '  legacyBadge: string;',
                    '}',
                ],
                added_lines=[
                    "router.delete('/api/users', listUsers);",
                    'export interface UserResponse {',
                    '  id: string;',
                    '}',
                ],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = {f['ruleId'] for f in res['findings']}
        self.assertIn('removed_serializer_field', rule_ids)
        self.assertIn('changed_http_method', rule_ids)
        self.assertIn('removed_interface_field', rule_ids)


class DatabaseAndConfigTests(unittest.TestCase):
    """Tests for Category C: models, migrations, SQL, env vars, and .env templates."""

    def test_model_field_and_django_migrations(self):
        diff = (
            _make_diff(
                'backend/apps/orders/models.py',
                removed_lines=['    legacy_code = models.CharField(max_length=32)'],
            )
            + _make_diff(
                'backend/apps/orders/migrations/0004_breaking.py',
                added_lines=[
                    "        migrations.RemoveField(model_name='order', name='legacy_code'),",
                    "        migrations.DeleteModel(name='OldAuditLog'),",
                    '        migrations.AddField(',
                    "            model_name='order',",
                    "            name='tenant_slug',",
                    '            field=models.CharField(max_length=64),',
                    '        ),',
                    '        migrations.AddField(',
                    "            model_name='order',",
                    "            name='safe_note',",
                    "            field=models.CharField(max_length=64, null=True),",
                    '        ),',
                ],
            )
            + _make_diff(
                'backend/db/cleanup.sql',
                added_lines=[
                    'DROP TABLE old_sessions;',
                    'ALTER TABLE orders DROP COLUMN legacy_code;',
                ],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = [f['ruleId'] for f in res['findings']]
        self.assertEqual(res['verdict'], 'Likely breaking')
        self.assertIn('removed_model_field', rule_ids)
        self.assertIn('migration_remove_field', rule_ids)
        self.assertIn('migration_delete_model', rule_ids)
        self.assertIn('migration_non_null_add_field', rule_ids)
        self.assertIn('sql_drop_table', rule_ids)
        self.assertIn('sql_drop_column', rule_ids)
        # Ensure nullable AddField was NOT flagged
        self.assertFalse(any('safe_note' in f['title'] for f in res['findings']))

    def test_env_vars_and_dotenv_example_changes(self):
        diff = (
            _make_diff(
                'backend/config.py',
                removed_lines=["REDIS_URL = os.getenv('OLD_REDIS_URL')"],
                added_lines=["REDIS_URL = os.getenv('PRIMARY_REDIS_URL')"],
            )
            + _make_diff(
                'frontend/src/env.ts',
                removed_lines=['const base = import.meta.env.VITE_OLD_API;'],
                added_lines=['const flag = process.env.NEW_FEATURE_FLAG;'],
            )
            + _make_diff(
                '.env.example',
                removed_lines=['LEGACY_WEBHOOK_URL=https://example.com/hook'],
                added_lines=['WEBHOOK_ENDPOINT_URL=https://example.com/v2/hook'],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = {f['ruleId'] for f in res['findings']}
        self.assertIn('renamed_env_var', rule_ids)
        self.assertIn('renamed_config_key', rule_ids)
        self.assertEqual(res['verdict'], 'Likely breaking')


class PackageAndContractTests(unittest.TestCase):
    """Tests for Category D: package.json, requirements.txt, and OpenAPI/JSON Schema."""

    def test_package_json_and_requirements_major_bumps(self):
        diff = (
            _make_diff(
                'package.json',
                removed_lines=[
                    '  "main": "./dist/index.js",',
                    '  "exports": { ".": "./dist/index.js" },',
                    '  "bin": { "cli": "./bin/cli.js" },',
                    '    "react": "^18.2.0",',
                ],
                added_lines=[
                    '  "main": "./dist/cjs/index.js",',
                    '  "exports": { ".": "./dist/esm/index.js" },',
                    '  "bin": { "cli": "./dist/cli.js" },',
                    '    "react": "^19.0.0",',
                ],
            )
            + _make_diff(
                'backend/requirements.txt',
                removed_lines=['Django==4.2.10'],
                added_lines=['Django==5.2.20'],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        rule_ids = [f['ruleId'] for f in res['findings']]
        self.assertEqual(res['verdict'], 'Likely breaking')
        self.assertEqual(rule_ids.count('package_entrypoint_changed'), 3)
        self.assertEqual(rule_ids.count('major_dependency_bump'), 2)

    def test_openapi_yaml_and_json_schema_breaking_changes(self):
        yaml_diff = _make_diff(
            'docs/openapi.yaml',
            context_before=[
                'openapi: 3.0.3',
                'paths:',
                '  /users:',
                '    get:',
                '      summary: List users',
            ],
            removed_lines=[
                '  /legacy-users:',
                '    get:',
                '      summary: Legacy list',
            ],
            context_after=[
                'components:',
                '  schemas:',
                '    User:',
                '      type: object',
                '      required:',
                '        - id',
            ],
            added_lines=[
                '        - org_id',
            ],
        )
        yaml_props_diff = _make_diff(
            'docs/openapi.yaml',
            start_line=20,
            context_before=[
                '      properties:',
                '        id:',
                '          type: string',
            ],
            removed_lines=[
                '        legacy_role:',
                '          type: string',
            ],
            context_after=[
                '        status:',
                '          type: string',
                '          enum:',
                '            - active',
            ],
        )
        yaml_enum_diff = _make_diff(
            'docs/openapi.yaml',
            start_line=35,
            context_before=[
                'openapi: 3.0.3',
                '          enum:',
                '            - active',
            ],
            removed_lines=[
                '            - pending_legacy',
            ],
        )
        json_diff = _make_diff(
            'schemas/order.schema.json',
            context_before=[
                '{',
                '  "required": ["id"],',
                '  "properties": {',
                '    "id": { "type": "string" },',
            ],
            removed_lines=[
                '    "oldCode": { "type": "string" }',
            ],
            added_lines=[
                '  "required": ["id", "currency"],',
            ],
        )
        res = analyze_pr_breaking_changes(yaml_diff + yaml_props_diff + yaml_enum_diff + json_diff)
        rule_ids = {f['ruleId'] for f in res['findings']}
        self.assertIn('openapi_removed_path', rule_ids)
        self.assertIn('schema_added_required', rule_ids)
        self.assertIn('schema_removed_property', rule_ids)
        self.assertIn('schema_removed_enum', rule_ids)


class CrossCheckAndSecurityTests(unittest.TestCase):
    """Tests for usage cross-check, secret redaction, verdict logic, and budgets."""

    def test_usage_crosscheck_upgrades_severity_and_caps_repo_files(self):
        diff = (
            _make_diff(
                'backend/services/pricing.py',
                removed_lines=['def old_discount_calc(amount):', '    return amount * 0.9'],
            )
            + _make_diff(
                'backend/services/checkout.py',
                context_before=['def run_checkout(total):'],
                added_lines=['    return old_discount_calc(total)'],
            )
            + _make_diff(
                'backend/services/cleaned.py',
                removed_lines=['    val = old_discount_calc(10)'],
                added_lines=['    val = new_discount_calc(10)'],
            )
        )

        # Provide 15 tree entries; ensure at most max_repo_files=10 are fetched
        tree_entries = [
            {'path': f'backend/services/caller_{i}.py', 'type': 'blob', 'size': 120}
            for i in range(15)
        ]
        fetch_mock = MagicMock(side_effect=lambda p: (
            'from .pricing import old_discount_calc\n' if p.endswith('caller_0.py') else 'def noop():\n    pass\n'
        ))

        res = analyze_pr_breaking_changes(
            diff,
            repo_tree_entries=tree_entries,
            fetch_file_fn=fetch_mock,
            max_repo_files=10,
        )
        self.assertEqual(res['repoFilesChecked'], 10)
        self.assertEqual(fetch_mock.call_count, 10)
        finding = next(f for f in res['findings'] if f['symbol'] == 'old_discount_calc')
        self.assertTrue(finding['stillReferenced'])
        self.assertEqual(finding['severity'], 'Breaking')
        self.assertEqual(res['verdict'], 'Likely breaking')
        self.assertIn('backend/services/checkout.py', finding['referencedIn'])
        self.assertIn('backend/services/caller_0.py', finding['referencedIn'])
        # cleaned.py removed its call site on '-' line so must NOT be flagged
        self.assertNotIn('backend/services/cleaned.py', finding['referencedIn'])
        self.assertIn('checkout.py', finding['affected'])

    def test_secrets_are_redacted_in_before_and_after_snippets(self):
        raw_gh = 'ghp_' + 'AbCdEfGhIjKlMnOpQrStUvWxYz123456'
        raw_pwd = 'SuperSecretProdPass!99'
        diff = _make_diff(
            'backend/settings.py',
            removed_lines=[f'LEGACY_TOKEN = "{raw_gh}"'],
            added_lines=[f'password = "{raw_pwd}"'],
        )
        res = analyze_pr_breaking_changes(diff)
        serialized = json.dumps(res)
        self.assertNotIn(raw_gh, serialized)
        self.assertNotIn(raw_pwd, serialized)
        self.assertNotIn(raw_gh, res['markdownReport'])
        self.assertNotIn(raw_pwd, res['markdownReport'])
        for f in res['findings']:
            self.assertNotIn(raw_gh, f['beforeSnippet'])
            self.assertNotIn(raw_pwd, f['afterSnippet'])

    def test_clean_diff_and_lockfile_skipped(self):
        diff = (
            _make_diff(
                'package-lock.json',
                removed_lines=['"version": "1.0.0"'],
                added_lines=['"version": "2.0.0"'],
            )
            + _make_diff(
                'backend/app.py',
                context_before=['def greet(name):'],
                added_lines=['    # minor comment'],
            )
        )
        res = analyze_pr_breaking_changes(diff)
        self.assertEqual(res['verdict'], 'No breaking changes')
        self.assertEqual(res['filesScanned'], 1)
        self.assertEqual(res['filesSkipped'], 1)
        self.assertEqual(res['findings'], [])

    def test_large_10000_line_diff_obeys_caps_and_time_budget(self):
        # Build a ~10,000-line unified diff across 60 files with breaking symbol removals
        chunks = []
        for file_idx in range(60):
            removed = [f'def removed_fn_{file_idx}_{j}(a, b):' for j in range(85)]
            added = [f'def replacement_fn_{file_idx}_{j}(a):' for j in range(85)]
            chunks.append(_make_diff(f'backend/mod_{file_idx}.py', removed_lines=removed, added_lines=added))
        large_diff = ''.join(chunks)
        line_count = len(large_diff.splitlines())
        self.assertGreaterEqual(line_count, 10_000)

        tracemalloc.start()
        t0 = time.monotonic()
        res = analyze_pr_breaking_changes(large_diff, time_budget_sec=2.0, max_files=50, max_findings=100)
        elapsed = time.monotonic() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertLess(elapsed, 2.0)
        self.assertLessEqual(res['filesScanned'], 50)
        self.assertLessEqual(len(res['findings']), 100)
        self.assertTrue(res['truncated'])
        self.assertLess(peak_bytes, 64 * 1024 * 1024)

        # Tight time budget forces early truncation
        tight = analyze_pr_breaking_changes(large_diff, time_budget_sec=0.0, max_files=50, max_findings=100)
        self.assertTrue(tight['truncated'])


if __name__ == '__main__':
    unittest.main()
