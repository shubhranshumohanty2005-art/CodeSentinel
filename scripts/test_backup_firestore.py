# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for scripts/backup-firestore.py."""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import gzip
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).with_name('backup-firestore.py')
SPEC = importlib.util.spec_from_file_location('backup_firestore', SCRIPT_PATH)
assert SPEC and SPEC.loader
backup_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup_mod)


class _FakeGeoPoint:
    def __init__(self, latitude: float, longitude: float) -> None:
        self.latitude = latitude
        self.longitude = longitude


class _FakeDocRef:
    def __init__(self, path: str, subcollections: dict[str, _FakeCollection] | None = None) -> None:
        self.path = path
        self._subcollections = subcollections or {}

    def collections(self):
        return list(self._subcollections.values())


class _FakeDocSnap:
    def __init__(self, doc_id: str, data: dict, path: str, subcollections: dict[str, _FakeCollection] | None = None):
        self.id = doc_id
        self._data = data
        self.reference = _FakeDocRef(path, subcollections)

    def to_dict(self) -> dict:
        return dict(self._data)


class _FakeCollection:
    def __init__(self, coll_id: str, docs: list[_FakeDocSnap]) -> None:
        self.id = coll_id
        self._docs = docs

    def stream(self):
        return iter(self._docs)


class _FakeFirestoreDB:
    def __init__(self, collections: dict[str, _FakeCollection]) -> None:
        self._collections = collections

    def collection(self, name: str) -> _FakeCollection:
        return self._collections.get(name, _FakeCollection(name, []))


def _build_fake_db(
    *,
    fake_token: str = 'gAAAAABfake_encrypted_token_DO_NOT_PRINT_12345',
    fake_uid: str = 'uid_secret_alice_999',
) -> _FakeFirestoreDB:
    repo_subcollections = {
        'pr_reviews': _FakeCollection(
            'pr_reviews',
            [
                _FakeDocSnap(
                    '42',
                    {
                        'summary': 'SECRET_DOC_BODY_SHOULD_NOT_APPEAR',
                        'aiProvider': 'nvidia',
                        'createdAt': dt.datetime(2026, 12, 1, 12, 30, 0, tzinfo=dt.timezone.utc),
                    },
                    f'users/{fake_uid}/repo_data/repo-1/pr_reviews/42',
                )
            ],
        ),
        'security_scans': _FakeCollection(
            'security_scans',
            [
                _FakeDocSnap(
                    '42',
                    {'findings': [], 'score': 98},
                    f'users/{fake_uid}/repo_data/repo-1/security_scans/42',
                )
            ],
        ),
        'dep_health': _FakeCollection(
            'dep_health',
            [
                _FakeDocSnap(
                    'latest',
                    {'status': 'ok'},
                    f'users/{fake_uid}/repo_data/repo-1/dep_health/latest',
                )
            ],
        ),
        'coverage_gaps': _FakeCollection(
            'coverage_gaps',
            [
                _FakeDocSnap(
                    '42',
                    {'gaps': ['file.py']},
                    f'users/{fake_uid}/repo_data/repo-1/coverage_gaps/42',
                )
            ],
        ),
        'breaking_changes': _FakeCollection(
            'breaking_changes',
            [
                _FakeDocSnap(
                    '42',
                    {'breaking': False},
                    f'users/{fake_uid}/repo_data/repo-1/breaking_changes/42',
                )
            ],
        ),
        'docs': _FakeCollection(
            'docs',
            [_FakeDocSnap('d1', {'title': 'Changelog'}, f'users/{fake_uid}/repo_data/repo-1/docs/d1')],
        ),
        'triage': _FakeCollection(
            'triage',
            [_FakeDocSnap('7', {'priority': 'high'}, f'users/{fake_uid}/repo_data/repo-1/triage/7')],
        ),
        'tests': _FakeCollection(
            'tests',
            [_FakeDocSnap('t1', {'framework': 'unittest'}, f'users/{fake_uid}/repo_data/repo-1/tests/t1')],
        ),
        'health_reports': _FakeCollection(
            'health_reports',
            [_FakeDocSnap('h1', {'grade': 'A'}, f'users/{fake_uid}/repo_data/repo-1/health_reports/h1')],
        ),
    }

    user_doc = _FakeDocSnap(
        fake_uid,
        {
            'githubLogin': 'alice',
            'githubTokenEncrypted': fake_token,
            'updatedAt': dt.datetime(2026, 12, 2, 0, 0, 0),  # naive datetime
            'lastDate': dt.date(2026, 12, 2),
            'rawDigest': b'\x01\x02\x03\x04',
            'location': _FakeGeoPoint(12.9716, 77.5946),
            'primaryRepoRef': _FakeDocRef(f'users/{fake_uid}/repos/repo-1'),
            'tags': {'beta', 'alpha'},
        },
        f'users/{fake_uid}',
        subcollections={
            'repos': _FakeCollection(
                'repos',
                [_FakeDocSnap('repo-1', {'name': 'CodeSentinel'}, f'users/{fake_uid}/repos/repo-1')],
            ),
            'consent_records': _FakeCollection(
                'consent_records',
                [
                    _FakeDocSnap(
                        '2026-12-01T00:00:00',
                        {'accepted': True},
                        f'users/{fake_uid}/consent_records/2026-12-01T00:00:00',
                    )
                ],
            ),
            'repo_data': _FakeCollection(
                'repo_data',
                [
                    _FakeDocSnap(
                        'repo-1',
                        {'repoId': 'repo-1'},
                        f'users/{fake_uid}/repo_data/repo-1',
                        subcollections=repo_subcollections,
                    )
                ],
            ),
        },
    )

    legacy_repo_doc = _FakeDocSnap(
        'legacy-repo',
        {'name': 'Legacy'},
        'repos/legacy-repo',
        subcollections={
            'pr_reviews': _FakeCollection(
                'pr_reviews',
                [_FakeDocSnap('1', {'summary': 'legacy review'}, 'repos/legacy-repo/pr_reviews/1')],
            )
        },
    )

    return _FakeFirestoreDB({
        'users': _FakeCollection('users', [user_doc]),
        'repos': _FakeCollection('repos', [legacy_repo_doc]),
    })


class BackupFirestoreTests(unittest.TestCase):
    def test_skip_when_env_var_unset(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop('FIREBASE_BACKUP_SA_JSON', None)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = backup_mod.main(['--out', 'unused.json.gz'])
        self.assertEqual(rc, 0)
        self.assertIn('skip', stdout.getvalue().lower())
        self.assertEqual(stderr.getvalue(), '')

    def test_invalid_env_json_exits_nonzero_without_echoing_secret(self):
        fake_bad_secret = 'SUPER_SECRET_INVALID_JSON_TOKEN_XYZ'
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {'FIREBASE_BACKUP_SA_JSON': fake_bad_secret}, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = backup_mod.main(['--out', 'unused.json.gz'])
        self.assertEqual(rc, 1)
        self.assertNotIn(fake_bad_secret, stdout.getvalue())
        self.assertNotIn(fake_bad_secret, stderr.getvalue())

    def test_dry_run_counts_without_writing_file_or_leaking_values(self):
        fake_token = 'ghp_FAKE_SUPER_SECRET_TOKEN_98765'
        fake_uid = 'uid_sensitive_do_not_log'
        db = _build_fake_db(fake_token=fake_token, fake_uid=fake_uid)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / 'should-not-exist.json.gz'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = backup_mod.main(['--dry-run', '--out', str(out_path)], db=db)

            self.assertEqual(rc, 0)
            self.assertFalse(out_path.exists())
            combined = stdout.getvalue() + stderr.getvalue()
            self.assertIn('mode=dry-run', combined)
            self.assertIn('count users=1', combined)
            self.assertIn('count users/repo_data/pr_reviews=1', combined)
            self.assertIn('count users/repo_data/security_scans=1', combined)
            self.assertIn('count users/repo_data/dep_health=1', combined)
            self.assertIn('count users/repo_data/coverage_gaps=1', combined)
            self.assertIn('count users/repo_data/breaking_changes=1', combined)
            self.assertIn('count repos/pr_reviews=1', combined)
            self.assertIn('count totalDocuments=15', combined)
            # Zero sensitive values printed to stdout/stderr
            self.assertNotIn(fake_token, combined)
            self.assertNotIn(fake_uid, combined)
            self.assertNotIn('SECRET_DOC_BODY_SHOULD_NOT_APPEAR', combined)

    def test_serialization_and_gzip_archive_roundtrip(self):
        fake_token = 'gAAAAABfake_cipher_blob_for_roundtrip'
        fake_uid = 'uid_alice'
        db = _build_fake_db(fake_token=fake_token, fake_uid=fake_uid)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / 'backup.json.gz'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = backup_mod.main(['--out', str(out_path)], db=db)

            self.assertEqual(rc, 0)
            self.assertTrue(out_path.is_file())

            with gzip.open(out_path, 'rt', encoding='utf-8') as fh:
                loaded = json.load(fh)

            meta = loaded['metadata']
            self.assertEqual(meta['schemaVersion'], 1)
            self.assertTrue(meta['includesEncryptedTokens'])
            self.assertEqual(meta['counts']['users'], 1)
            self.assertEqual(meta['counts']['users/repo_data/pr_reviews'], 1)
            self.assertEqual(meta['counts']['redactedFields'], 0)

            user_fields = loaded['data']['users'][fake_uid]['fields']
            self.assertEqual(user_fields['githubTokenEncrypted'], fake_token)
            self.assertEqual(user_fields['updatedAt'], {'__type__': 'datetime', 'value': '2026-12-02T00:00:00+00:00'})
            self.assertEqual(user_fields['lastDate'], {'__type__': 'date', 'value': '2026-12-02'})
            self.assertEqual(
                user_fields['rawDigest'],
                {'__type__': 'bytes', 'base64': base64.b64encode(b'\x01\x02\x03\x04').decode('ascii')},
            )
            self.assertEqual(
                user_fields['location'],
                {'__type__': 'geopoint', 'latitude': 12.9716, 'longitude': 77.5946},
            )
            self.assertEqual(
                user_fields['primaryRepoRef'],
                {'__type__': 'ref', 'path': f'users/{fake_uid}/repos/repo-1'},
            )
            self.assertEqual(user_fields['tags'], ['alpha', 'beta'])

            # Never leak document contents or secrets to stdout/stderr
            combined = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn(fake_token, combined)
            self.assertNotIn(fake_uid, combined)
            self.assertNotIn('SECRET_DOC_BODY_SHOULD_NOT_APPEAR', combined)

    def test_exclude_secrets_redacts_encrypted_token_fields(self):
        fake_token = 'gAAAAABmust_be_redacted_999'
        fake_uid = 'uid_bob'
        db = _build_fake_db(fake_token=fake_token, fake_uid=fake_uid)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / 'backup-redacted.json'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = backup_mod.main(['--exclude-secrets', '--out', str(out_path)], db=db)

            self.assertEqual(rc, 0)
            loaded = json.loads(out_path.read_text(encoding='utf-8'))
            self.assertTrue(loaded['metadata']['excludeSecrets'])
            self.assertFalse(loaded['metadata']['includesEncryptedTokens'])
            self.assertEqual(loaded['metadata']['counts']['redactedFields'], 1)
            self.assertEqual(
                loaded['data']['users'][fake_uid]['fields']['githubTokenEncrypted'],
                '[REDACTED]',
            )
            self.assertEqual(loaded['data']['users'][fake_uid]['fields']['githubLogin'], 'alice')
            self.assertNotIn(fake_token, out_path.read_text(encoding='utf-8'))
            self.assertNotIn(fake_token, stdout.getvalue() + stderr.getvalue())

    def test_collections_filter_limits_export(self):
        db = _build_fake_db()
        archive = backup_mod.export_firestore(db, collections=('repos',))
        self.assertEqual(list(archive['data'].keys()), ['repos'])
        self.assertEqual(archive['metadata']['counts']['totalDocuments'], 2)
        self.assertNotIn('users', archive['data'])


if __name__ == '__main__':
    unittest.main()
