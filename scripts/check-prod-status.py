# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Validate CodeSentinel /api/status payloads for production monitoring."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HEALTHY_TOP_LEVEL_STATUSES = frozenset({'ok', 'healthy', 'operational'})
ALLOWED_PROVIDER_STATUSES = frozenset(
    {'unknown', 'ok', 'healthy', 'degraded', 'capped', 'warning', 'circuit_open'}
)
REDIS_LIMIT_ERROR_MARKERS = (
    'max_requests_limit_exceeded',
    'max_daily_request_limit_exceeded',
)
MAX_OPEN_CIRCUITS_FAIL = 3
MAX_CONSECUTIVE_NON_NORMAL_BUDGET = 2
USER_AGENT = 'CodeSentinel-ProdMonitor/1.0'


def _find_redis_limit_errors(rate_limit: object) -> list[str]:
    if not isinstance(rate_limit, dict):
        return []
    last_errors = rate_limit.get('last_errors')
    if not isinstance(last_errors, list):
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for entry in last_errors:
        candidates: list[str] = []
        if isinstance(entry, str):
            candidates.append(entry.lower())
        elif isinstance(entry, dict):
            error_field = entry.get('error')
            if isinstance(error_field, str):
                candidates.append(error_field.lower())
            for value in entry.values():
                if isinstance(value, str):
                    candidates.append(value.lower())
        for text in candidates:
            for marker in REDIS_LIMIT_ERROR_MARKERS:
                if marker in text and marker not in seen:
                    seen.add(marker)
                    matched.append(marker)
    return matched


def _check_providers(providers: object, errors: list[str], warnings: list[str]) -> None:
    if providers is None:
        return
    if not isinstance(providers, dict):
        errors.append('Invalid providers object in /api/status')
        return
    for name, info in providers.items():
        if info is None or info == 'unknown':
            continue
        if not isinstance(info, dict):
            errors.append(f'Invalid provider entry for {name}: {type(info).__name__}')
            continue
        status = info.get('status')
        if status is not None and status not in ALLOWED_PROVIDER_STATUSES:
            errors.append(f'Invalid provider status for {name}: {status!r}')
        elif status == 'degraded':
            warnings.append(f'Provider {name} status is degraded.')


def evaluate_backend_status(
    http_status: int,
    data: object,
    *,
    prev_consecutive_non_normal: int = 0,
) -> dict[str, Any]:
    """
    Evaluate a /api/status response and return pass/fail details.

    Accepts null/"unknown" AI quota and provider fields when snapshot.available
    is false (or omitted). Tracks consecutive non-normal redis_budget.mode runs
    and warns on the first non-normal run before failing on the second.
    """
    errors: list[str] = []
    warnings: list[str] = []
    prev_count = max(0, int(prev_consecutive_non_normal))

    if http_status != 200:
        msg = f'GET /api/status returned HTTP {http_status}'
        return {
            'ok': False,
            'errors': [msg],
            'warnings': warnings,
            'detail': msg,
            'redis_budget_mode': None,
            'consecutive_non_normal': prev_count,
        }

    if not isinstance(data, dict):
        msg = 'Invalid JSON object in /api/status'
        return {
            'ok': False,
            'errors': [msg],
            'warnings': warnings,
            'detail': msg,
            'redis_budget_mode': None,
            'consecutive_non_normal': prev_count,
        }

    top_status = data.get('status')
    if top_status not in HEALTHY_TOP_LEVEL_STATUSES:
        errors.append(f'Unhealthy top-level status in /api/status: {top_status!r}')

    version = data.get('version')
    if not version:
        errors.append('Missing version in /api/status')

    snapshot = data.get('snapshot')
    snapshot_available = isinstance(snapshot, dict) and snapshot.get('available') is True

    ai = data.get('ai')
    quota_exhausted: object = None
    open_circuits: list[object] = []
    if not isinstance(ai, dict):
        errors.append('Missing ai object in /api/status')
    else:
        quota_exhausted = ai.get('quota_exhausted')
        if snapshot_available:
            if 'quota_exhausted' not in ai or (
                not isinstance(quota_exhausted, bool) and quota_exhausted is not None
            ):
                errors.append('Missing or invalid ai.quota_exhausted in /api/status')
        elif (
            quota_exhausted is not None
            and quota_exhausted != 'unknown'
            and not isinstance(quota_exhausted, bool)
        ):
            errors.append('Invalid ai.quota_exhausted in /api/status')

        if quota_exhausted is True:
            warnings.append('AI daily quota is currently marked exhausted (ai.quota_exhausted=true).')

        raw_circuits = ai.get('open_circuits')
        if 'open_circuits' not in ai or not isinstance(raw_circuits, list):
            errors.append('Missing or invalid ai.open_circuits in /api/status')
        else:
            open_circuits = raw_circuits
            if len(open_circuits) >= MAX_OPEN_CIRCUITS_FAIL:
                errors.append(f'All AI provider circuits open: {open_circuits}')
            elif open_circuits:
                warnings.append(
                    f'Open AI circuits detected (non-fatal fallback active): {open_circuits}'
                )

    _check_providers(data.get('providers'), errors, warnings)

    rate_limit = data.get('rate_limit')
    for marker in _find_redis_limit_errors(rate_limit):
        errors.append(f'Redis request limit error in rate_limit.last_errors: {marker}')

    redis_budget = rate_limit.get('redis_budget') if isinstance(rate_limit, dict) else None
    budget_mode = redis_budget.get('mode') if isinstance(redis_budget, dict) else None
    if isinstance(budget_mode, str) and budget_mode != 'normal':
        consecutive_non_normal = prev_count + 1
        if consecutive_non_normal >= MAX_CONSECUTIVE_NON_NORMAL_BUDGET:
            errors.append(
                f'Redis budget mode is {budget_mode!r} for {consecutive_non_normal} consecutive runs'
            )
        else:
            warnings.append(
                f'Redis budget mode is {budget_mode!r} '
                f'(run {consecutive_non_normal}/{MAX_CONSECUTIVE_NON_NORMAL_BUDGET} before failing).'
            )
    else:
        consecutive_non_normal = 0

    detail = (
        f'HTTP {http_status}; status={top_status}; version={version}; '
        f'snapshot_available={snapshot_available}; quota_exhausted={quota_exhausted}; '
        f'open_circuits={open_circuits}; redis_budget_mode={budget_mode}'
    )
    if errors:
        detail = '; '.join(errors)

    return {
        'ok': not errors,
        'errors': errors,
        'warnings': warnings,
        'detail': detail,
        'redis_budget_mode': budget_mode if isinstance(budget_mode, str) else None,
        'consecutive_non_normal': consecutive_non_normal,
    }


def load_monitor_state(path: Path | None) -> dict[str, Any]:
    """Load persisted prod-monitor state JSON, defaulting safely when absent or invalid."""
    default = {'redis_budget_mode': 'normal', 'consecutive_non_normal': 0}
    if not path or not path.is_file():
        return default
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return default
    if not isinstance(loaded, dict):
        return default
    raw_count = loaded.get('consecutive_non_normal', 0)
    count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0 else 0
    raw_mode = loaded.get('redis_budget_mode')
    mode = raw_mode if isinstance(raw_mode, str) else 'normal'
    return {'redis_budget_mode': mode, 'consecutive_non_normal': count}


def save_monitor_state(path: Path, state: dict[str, Any]) -> None:
    """Persist prod-monitor state JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, sort_keys=True) + '\n', encoding='utf-8')


def fetch_status(url: str, timeout: int = 45) -> tuple[int, dict[str, Any]]:
    """Perform a GET request to /api/status and parse JSON."""
    req = urllib.request.Request(
        url,
        method='GET',
        headers={
            'User-Agent': USER_AGENT,
            'Accept': 'application/json',
            'Cache-Control': 'no-cache',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            body = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {}
        return exc.code, payload
    return status, json.loads(body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Validate CodeSentinel /api/status payload.')
    parser.add_argument('--url', help='Full /api/status URL to query.')
    parser.add_argument('--json-file', type=Path, help='Read payload from a local JSON file instead of HTTP.')
    parser.add_argument('--state-file', type=Path, help='Optional JSON file tracking consecutive budget mode runs.')
    parser.add_argument('--http-status', type=int, default=200, help='HTTP status to pair with --json-file.')
    parser.add_argument('--timeout', type=int, default=45, help='HTTP request timeout in seconds.')
    args = parser.parse_args(argv)

    if bool(args.url) == bool(args.json_file):
        parser.error('Provide exactly one of --url or --json-file.')

    prev_state = load_monitor_state(args.state_file)
    if args.json_file:
        http_status = args.http_status
        data = json.loads(args.json_file.read_text(encoding='utf-8'))
    else:
        http_status, data = fetch_status(args.url, timeout=args.timeout)

    result = evaluate_backend_status(
        http_status,
        data,
        prev_consecutive_non_normal=prev_state['consecutive_non_normal'],
    )

    new_state = {
        'redis_budget_mode': result['redis_budget_mode'] or 'normal',
        'consecutive_non_normal': result['consecutive_non_normal'],
    }
    state_changed = new_state != prev_state
    if args.state_file:
        save_monitor_state(args.state_file, new_state)

    github_output = os.environ.get('GITHUB_OUTPUT')
    if github_output:
        with open(github_output, 'a', encoding='utf-8') as fh:
            fh.write(f"state_changed={'true' if state_changed else 'false'}\n")

    for warning in result['warnings']:
        print(f'[WARN] {warning}')
    if result['ok']:
        print(f"[PASS] {result['detail']}")
        return 0
    print(f"[FAIL] {result['detail']}")
    return 1


if __name__ == '__main__':
    sys.exit(main())
