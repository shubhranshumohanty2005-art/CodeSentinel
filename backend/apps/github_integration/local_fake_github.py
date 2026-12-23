# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Deterministic fake GitHub data for local development only.

Used only when ``LOCAL_FAKE_GITHUB`` is enabled via ``local_dev_enabled`` (which is
always False in production / on Render). Provides one repo with 17 open PRs and
32 open issues so the batch flow can be exercised without real GitHub access.
"""

from __future__ import annotations

OWNER = 'local'
NAME = 'demo-repo'
FULL_NAME = f'{OWNER}/{NAME}'

_ISSUE_LABELS = ({'name': 'bug'}, {'name': 'enhancement'}, {'name': 'docs'})


def _pr(number: int) -> dict:
    return {
        'number': number,
        'title': f'Local PR {number}',
        'html_url': f'https://example.test/{FULL_NAME}/pull/{number}',
        'state': 'open',
        'user': {'login': 'local-dev'},
        'head': {'sha': f'sha-{number}'},
        'created_at': f'2026-12-{(number % 20) + 1:02d}T00:00:00Z',
        'updated_at': f'2026-12-{(number % 20) + 1:02d}T12:00:00Z',
    }


def _issue(number: int) -> dict:
    return {
        'number': number,
        'title': f'Local issue {number}',
        'html_url': f'https://example.test/{FULL_NAME}/issues/{number}',
        'state': 'open',
        'labels': [dict(_ISSUE_LABELS[number % len(_ISSUE_LABELS)])],
        'created_at': f'2026-11-{(number % 20) + 1:02d}T00:00:00Z',
    }


PR_COUNT = 17
ISSUE_COUNT = 32
PRS = [_pr(i) for i in range(1, PR_COUNT + 1)]
ISSUES = [_issue(100 + i) for i in range(1, ISSUE_COUNT + 1)]

_DIFF = (
    'diff --git a/app.py b/app.py\n'
    '--- a/app.py\n'
    '+++ b/app.py\n'
    '@@ -1,2 +1,3 @@\n'
    ' def hello():\n'
    '-    return 1\n'
    '+    # local fake change\n'
    '+    return 2\n'
)


def pull_requests(page: int = 1, per_page: int = 30, **kwargs):
    return list(PRS) if int(page) == 1 else []


def issues(page: int = 1, per_page: int = 30, **kwargs):
    return list(ISSUES) if int(page) == 1 else []


def pr_diff(pr_number, **kwargs):
    return _DIFF


def repo(**kwargs):
    return {
        'id': 100001,
        'full_name': FULL_NAME,
        'name': NAME,
        'owner': {'login': OWNER},
        'private': False,
        'default_branch': 'main',
        'updated_at': '2026-12-23T00:00:00Z',
        'permissions': {'pull': True, 'push': True, 'admin': True},
    }


def user_repos(**kwargs):
    return [{
        'id': 100001,
        'full_name': FULL_NAME,
        'name': NAME,
        'owner': {'login': OWNER},
        'private': False,
        'connected': True,
        'default_branch': 'main',
        'updated_at': '2026-12-23T00:00:00Z',
    }]
