# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Export CodeSentinel Firestore collections to a timestamped JSON/JSON.gz archive.

Usage:
    # Skip cleanly (exit 0) if FIREBASE_BACKUP_SA_JSON is unset:
    python scripts/backup-firestore.py --out backup.json.gz

    # Run using an explicit service-account JSON file:
    python scripts/backup-firestore.py --service-account sa.json --out backup.json.gz

    # Inspect counts without writing an archive:
    python scripts/backup-firestore.py --service-account sa.json --dry-run

    # Redact encrypted/sensitive token fields in the exported archive:
    python scripts/backup-firestore.py --out backup.json.gz --exclude-secrets

Security invariants:
    - Never prints document contents, document IDs, user IDs, credentials, or secrets.
    - Reads credentials from FIREBASE_BACKUP_SA_JSON env var (preferred in CI) or
      --service-account <path>; never writes credential JSON to disk.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

# Exact top-level collections used by backend/apps/core/firestore_client.py.
# - users: users/{uid} with subcollections repos, consent_records, and repo_data
#   (where repo_data/{repo_id} holds pr_reviews, security_scans, dep_health,
#   coverage_gaps, breaking_changes, docs, triage, tests, health_reports).
# - repos: legacy unscoped fallback when uid is omitted (_repo_doc_ref).
DEFAULT_COLLECTIONS: tuple[str, ...] = ('users', 'repos')

KNOWN_USER_SUBCOLLECTIONS: tuple[str, ...] = (
    'repos',
    'consent_records',
    'repo_data',
)

KNOWN_REPO_SUBCOLLECTIONS: tuple[str, ...] = (
    'pr_reviews',
    'security_scans',
    'dep_health',
    'coverage_gaps',
    'breaking_changes',
    'docs',
    'triage',
    'tests',
    'health_reports',
)

# Field names redacted when --exclude-secrets is passed (matched case-insensitively).
SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset({
    'githubtokenencrypted',
    'githubtoken',
    'accesstoken',
    'refreshtoken',
    'apikey',
    'secret',
    'clientsecret',
    'webhooksecret',
    'password',
    'privatekey',
})

REDACTED_MARKER = '[REDACTED]'
SCHEMA_VERSION = 1
APP_NAME = 'codesentinel-backup'


def _is_sensitive_field(field_name: str) -> bool:
    return field_name.strip().lower() in SENSITIVE_FIELD_NAMES


def serialize_value(value: Any) -> Any:
    """Convert Firestore/Python values into lossless JSON-serializable structures."""
    if value is None or isinstance(value, (bool, int, str)):
        return value

    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return {'__type__': 'float', 'value': str(value)}
        return value

    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return {'__type__': 'datetime', 'value': value.isoformat()}

    if isinstance(value, dt.date):
        return {'__type__': 'date', 'value': value.isoformat()}

    if isinstance(value, (bytes, bytearray, memoryview)):
        encoded = base64.b64encode(bytes(value)).decode('ascii')
        return {'__type__': 'bytes', 'base64': encoded}

    # Firestore GeoPoint (duck-typed so firebase_admin is not required for tests)
    lat = getattr(value, 'latitude', None)
    lng = getattr(value, 'longitude', None)
    if lat is not None and lng is not None and not isinstance(value, dict):
        return {
            '__type__': 'geopoint',
            'latitude': float(lat),
            'longitude': float(lng),
        }

    # Firestore DocumentReference (duck-typed)
    ref_path = getattr(value, 'path', None)
    if isinstance(ref_path, str) and not isinstance(value, (dict, Path)):
        return {'__type__': 'ref', 'path': ref_path}

    if isinstance(value, dict):
        return {str(k): serialize_value(v) for k, v in value.items()}

    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            serialized = [serialize_value(item) for item in items]
            return sorted(serialized, key=lambda x: json.dumps(x, sort_keys=True))
        return [serialize_value(item) for item in items]

    return {'__type__': 'unknown', 'class': type(value).__name__, 'value': str(value)}


def _redact_mapping(mapping: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Recursively redact sensitive field names from a serialized mapping."""
    redacted_count = 0
    out: dict[str, Any] = {}
    for key, val in mapping.items():
        if _is_sensitive_field(key):
            out[key] = REDACTED_MARKER
            redacted_count += 1
        elif isinstance(val, dict):
            nested, count = _redact_mapping(val)
            out[key] = nested
            redacted_count += count
        elif isinstance(val, list):
            new_list = []
            for item in val:
                if isinstance(item, dict):
                    nested, count = _redact_mapping(item)
                    new_list.append(nested)
                    redacted_count += count
                else:
                    new_list.append(item)
            out[key] = new_list
        else:
            out[key] = val
    return out, redacted_count


def _export_collection(
    coll_ref: Any,
    path_key: str,
    counts: dict[str, int],
    *,
    exclude_secrets: bool,
    dry_run: bool,
) -> tuple[dict[str, Any], int]:
    """Recursively export a Firestore collection and all nested subcollections."""
    exported_docs: dict[str, Any] = {}
    redacted_total = 0

    for doc_snap in coll_ref.stream():
        counts[path_key] = counts.get(path_key, 0) + 1
        counts['totalDocuments'] += 1

        raw_fields = doc_snap.to_dict() or {}
        if exclude_secrets:
            serialized = serialize_value(raw_fields)
            fields, redacted = _redact_mapping(serialized)
            redacted_total += redacted
        else:
            fields = None if dry_run else serialize_value(raw_fields)

        subcollections: dict[str, Any] = {}
        doc_ref = getattr(doc_snap, 'reference', None)
        if doc_ref is not None and hasattr(doc_ref, 'collections'):
            for sub_ref in doc_ref.collections():
                sub_id = sub_ref.id
                sub_path_key = f'{path_key}/{sub_id}'
                sub_docs, sub_redacted = _export_collection(
                    sub_ref,
                    sub_path_key,
                    counts,
                    exclude_secrets=exclude_secrets,
                    dry_run=dry_run,
                )
                redacted_total += sub_redacted
                if not dry_run:
                    subcollections[sub_id] = sub_docs

        if not dry_run:
            exported_docs[str(doc_snap.id)] = {
                'fields': fields,
                'subcollections': subcollections,
            }

    return exported_docs, redacted_total


def export_firestore(
    db: Any,
    collections: tuple[str, ...] = DEFAULT_COLLECTIONS,
    *,
    exclude_secrets: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export the specified top-level Firestore collections into an archive dict."""
    counts: dict[str, int] = {'totalDocuments': 0}
    data: dict[str, Any] = {}
    redacted_fields = 0

    for coll_name in collections:
        coll_ref = db.collection(coll_name)
        exported, redacted = _export_collection(
            coll_ref,
            coll_name,
            counts,
            exclude_secrets=exclude_secrets,
            dry_run=dry_run,
        )
        redacted_fields += redacted
        if not dry_run:
            data[coll_name] = exported

    counts['redactedFields'] = redacted_fields

    encryption_note = (
        'Sensitive token fields redacted (--exclude-secrets).'
        if exclude_secrets
        else (
            'Encrypted fields (e.g. githubTokenEncrypted) are exported as Fernet/MultiFernet '
            'ciphertext at rest; store this archive privately and retain FIELD_ENCRYPTION_KEY.'
        )
    )

    return {
        'metadata': {
            'schemaVersion': SCHEMA_VERSION,
            'project': 'codesentinel',
            'createdAt': dt.datetime.now(dt.timezone.utc).isoformat(),
            'collections': list(collections),
            'knownUserSubcollections': list(KNOWN_USER_SUBCOLLECTIONS),
            'knownRepoSubcollections': list(KNOWN_REPO_SUBCOLLECTIONS),
            'dryRun': dry_run,
            'excludeSecrets': exclude_secrets,
            'includesEncryptedTokens': not exclude_secrets,
            'encryptionNote': encryption_note,
            'counts': counts,
        },
        'data': data,
    }


def _load_service_account_info(service_account_path: str | None) -> dict[str, Any] | None:
    """Load service account dict from --service-account or FIREBASE_BACKUP_SA_JSON."""
    if service_account_path:
        path = Path(service_account_path)
        if not path.is_file():
            raise ValueError('Service account file does not exist.')
        raw = path.read_text(encoding='utf-8')
    else:
        raw = os.environ.get('FIREBASE_BACKUP_SA_JSON', '').strip()
        if not raw:
            return None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError('Invalid service account JSON.') from exc

    if not isinstance(parsed, dict) or not parsed.get('project_id'):
        raise ValueError('Service account JSON must be an object containing project_id.')
    return parsed


def _init_firestore_client(sa_info: dict[str, Any]) -> Any:
    """Initialize an isolated firebase_admin app and return its Firestore client."""
    import firebase_admin
    from firebase_admin import credentials, firestore

    try:
        app = firebase_admin.get_app(APP_NAME)
    except ValueError:
        cred = credentials.Certificate(sa_info)
        app = firebase_admin.initialize_app(cred, name=APP_NAME)
    return firestore.client(app=app)


def write_archive(archive: dict[str, Any], out_path: str | Path) -> int:
    """Write archive dict as JSON or gzip-compressed JSON (if suffix is .gz)."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(archive, indent=2, sort_keys=True, ensure_ascii=False).encode('utf-8')

    if target.suffix == '.gz':
        with gzip.open(target, 'wb', compresslevel=9) as fh:
            fh.write(payload)
    else:
        target.write_bytes(payload)

    try:
        os.chmod(target, 0o600)
    except OSError:
        # Windows filesystems may ignore POSIX chmod bits.
        pass

    return target.stat().st_size


def _parse_collections(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_COLLECTIONS
    items = tuple(item.strip() for item in raw.split(',') if item.strip())
    if not items:
        raise ValueError('At least one collection name is required.')
    return items


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Backup CodeSentinel Firestore collections to JSON or JSON.gz.',
    )
    parser.add_argument(
        '--service-account',
        help='Path to a Firebase service account JSON file (falls back to FIREBASE_BACKUP_SA_JSON).',
    )
    parser.add_argument(
        '--out',
        help='Output archive path (.json or .json.gz). Required unless --dry-run is set.',
    )
    parser.add_argument(
        '--collections',
        help=(
            'Comma-separated top-level collections to export '
            f"(default: {','.join(DEFAULT_COLLECTIONS)})."
        ),
    )
    parser.add_argument(
        '--exclude-secrets',
        action='store_true',
        help='Redact sensitive/encrypted token fields (e.g. githubTokenEncrypted) in the archive.',
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Count documents and subcollections without writing an archive file.',
    )
    return parser


def _print_summary(metadata: dict[str, Any], out_path: str | None = None, size_bytes: int | None = None) -> None:
    """Print safe operational metadata only (never document contents or IDs)."""
    counts = metadata['counts']
    mode = 'dry-run' if metadata['dryRun'] else 'export'
    redacted_flag = 'yes' if metadata.get('excludeSecrets') else 'no'
    print(f'[backup] mode={mode} redacted={redacted_flag}')
    print(f'[backup] collections={",".join(metadata["collections"])}')
    for key in sorted(counts):
        print(f'[backup] count {key}={counts[key]}')
    if out_path is not None and size_bytes is not None:
        print(f'[backup] wrote archive path={out_path} bytes={size_bytes}')


def main(argv: list[str] | None = None, *, db: Any = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        collections = _parse_collections(args.collections)
    except ValueError as exc:
        print(f'[backup] error: {exc}', file=sys.stderr)
        return 1

    if not args.dry_run and not args.out:
        print('[backup] error: --out is required unless --dry-run is specified.', file=sys.stderr)
        return 1

    if db is None:
        try:
            sa_info = _load_service_account_info(args.service_account)
        except ValueError as exc:
            print(f'[backup] error: {exc}', file=sys.stderr)
            return 1

        if sa_info is None:
            print('[backup] skip: FIREBASE_BACKUP_SA_JSON is not set; skipping Firestore backup.')
            return 0

        try:
            db = _init_firestore_client(sa_info)
        except Exception as exc:
            print(f'[backup] error: failed to initialize Firestore client ({type(exc).__name__}).', file=sys.stderr)
            return 1

    try:
        archive = export_firestore(
            db,
            collections=collections,
            exclude_secrets=args.exclude_secrets,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f'[backup] error: export failed ({type(exc).__name__}).', file=sys.stderr)
        return 1

    if args.dry_run:
        _print_summary(archive['metadata'])
        return 0

    try:
        size_bytes = write_archive(archive, args.out)
    except Exception as exc:
        print(f'[backup] error: failed to write archive ({type(exc).__name__}).', file=sys.stderr)
        return 1

    _print_summary(archive['metadata'], out_path=args.out, size_bytes=size_bytes)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
