# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Repository-wide dependency health analyzer.

Discovers manifest and lockfiles from a repository file tree, parses declared
and resolved packages, queries npm and PyPI registries concurrently with a
24-hour Redis pipeline cache and global time budget, checks vulnerabilities via
OSV.dev, and computes version deltas, maintenance status, license hygiene,
risk ranking, and overall health score/grade.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import os
import re
import time
from typing import Callable
from urllib.parse import quote

import requests

from apps.core.redis_client import get_redis
from apps.github_integration.url_safety import (
    ALLOWED_REGISTRY_HOSTS,
    ensure_no_redirect_response,
    sanitize_cache_segment,
    validate_outbound_url,
)
from apps.security_scan.deps import (
    is_dependency_file,
    parse_manifest_content,
    query_osv_batch,
)

logger = logging.getLogger(__name__)

NPM_REGISTRY_URL = 'https://registry.npmjs.org/{package}/latest'
PYPI_REGISTRY_URL = 'https://pypi.org/pypi/{package}/json'
REGISTRY_CACHE_TTL_SECONDS = 86400
UNMAINTAINED_DAYS_THRESHOLD = 730
MAX_REGISTRY_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MB guard against huge packuments on 512 MB instances

_SKIP_PATH_SEGMENTS = (
    '/node_modules/',
    '/vendor/',
    '/dist/',
    '/build/',
    '/.venv/',
    '/venv/',
    '/__pycache__/',
)

_LOCKFILE_NAMES = frozenset({'package-lock.json', 'poetry.lock'})

_SEVERITY_ORDER = {
    'critical': 4,
    'high': 3,
    'medium': 2,
    'low': 1,
}

_SEVERITY_RISK_POINTS = {
    'critical': 1000,
    'high': 700,
    'medium': 450,
    'low': 250,
}

_SEVERITY_HEALTH_PENALTY = {
    'critical': 25.0,
    'high': 15.0,
    'medium': 8.0,
    'low': 4.0,
}

_UNKNOWN_LICENSE_VALUES = frozenset({'', 'unknown', 'none', 'null', 'n/a', 'na'})
_VERSION_CORE_RE = re.compile(r'^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$', re.IGNORECASE)
_PEP503_NORM_RE = re.compile(r'[-_.]+')


def select_manifest_paths(
    tree_entries: list[dict],
    max_manifests: int = 30,
) -> tuple[list[str], bool]:
    """
    Filter repository git tree entries to scannable dependency manifests.

    Skips non-blob entries and paths inside vendored, virtual environment, or
    build output directories, then caps at ``max_manifests`` returning
    ``(selected_paths, manifests_capped)``.
    """
    if not tree_entries:
        return [], False

    matched: list[str] = []
    seen: set[str] = set()

    for entry in tree_entries:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get('type')
        if entry_type and entry_type != 'blob':
            continue
        raw_path = entry.get('path')
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue

        normalized = raw_path.replace('\\', '/').strip()
        check_path = f"/{normalized.lstrip('/').lower()}"
        if any(seg in check_path for seg in _SKIP_PATH_SEGMENTS):
            continue
        if not is_dependency_file(normalized):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        matched.append(normalized)

    if max_manifests <= 0:
        return [], len(matched) > 0

    capped = len(matched) > max_manifests
    return matched[:max_manifests], capped


def _normalize_pkg_key(ecosystem: str, package: str) -> tuple[str, str]:
    """Return a canonical deduplication key ``(ecosystem, normalized_name)``."""
    lower = package.strip().lower()
    if ecosystem == 'PyPI':
        return ecosystem, _PEP503_NORM_RE.sub('-', lower)
    return ecosystem, lower


def _is_lockfile_path(file_path: str) -> bool:
    base = os.path.basename(file_path.replace('\\', '/').strip()).lower()
    return base in _LOCKFILE_NAMES


def _deduplicate_and_cap_packages(
    parsed_entries: list[dict],
    max_packages: int,
) -> tuple[list[dict], bool, int]:
    """
    Deduplicate parsed entries by ``(ecosystem, package)`` preferring lockfiles.

    Direct manifest declarations are prioritized over lockfile-only transitive
    dependencies when enforcing ``max_packages``.
    """
    chosen: dict[tuple[str, str], dict] = {}
    declared_direct: set[tuple[str, str]] = set()
    order: list[tuple[str, str]] = []

    for entry in parsed_entries:
        eco = entry['ecosystem']
        key = _normalize_pkg_key(eco, entry['package'])
        is_lock = _is_lockfile_path(entry['file'])
        if not is_lock:
            declared_direct.add(key)

        priority = (
            2 if is_lock else (1 if entry.get('isPinned') else 0),
            1 if entry.get('version') else 0,
        )
        candidate = {
            **entry,
            '_priority': priority,
            'source': 'lockfile' if is_lock else 'manifest',
        }

        if key not in chosen:
            chosen[key] = candidate
            order.append(key)
        elif priority > chosen[key]['_priority']:
            chosen[key] = candidate

    direct_items: list[dict] = []
    transitive_items: list[dict] = []
    for key in order:
        item = chosen[key]
        item.pop('_priority', None)
        if key in declared_direct:
            direct_items.append(item)
        else:
            transitive_items.append(item)

    ordered = direct_items + transitive_items
    total_unique = len(ordered)
    if max_packages <= 0:
        return [], total_unique > 0, total_unique

    capped = total_unique > max_packages
    return ordered[:max_packages], capped, total_unique


def _build_registry_cache_key(pkg: dict) -> str:
    eco = sanitize_cache_segment(pkg.get('ecosystem', ''))
    name = sanitize_cache_segment(pkg.get('package', ''), allow_slash=True, allow_at=True, max_len=214)
    ver = sanitize_cache_segment(pkg.get('version', ''))
    return f'dep_reg:v1:{eco}:{name}:{ver}'


def _read_registry_cache(packages: list[dict]) -> dict[int, dict]:
    """Batch-read registry metadata from Redis via a single pipeline (fail-open)."""
    if not packages:
        return {}
    try:
        client = get_redis()
    except Exception as exc:
        logger.warning('Redis client unavailable during registry cache read: %s', exc)
        return {}
    if not client:
        return {}

    try:
        pipe = client.pipeline()
        for pkg in packages:
            pipe.get(_build_registry_cache_key(pkg))
        raw_values = pipe.execute()
        hits: dict[int, dict] = {}
        for idx, raw in enumerate(raw_values):
            if raw is None:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get('status') == 'ok':
                    hits[idx] = parsed
            except (TypeError, ValueError):
                continue
        return hits
    except Exception as exc:
        logger.warning('Redis pipeline read failed for registry cache: %s', exc)
        return {}


def _write_registry_cache(entries: list[tuple[dict, dict]]) -> None:
    """Batch-write registry metadata to Redis with a 24h TTL via pipeline (fail-open)."""
    if not entries:
        return
    try:
        client = get_redis()
    except Exception as exc:
        logger.warning('Redis client unavailable during registry cache write: %s', exc)
        return
    if not client:
        return

    try:
        pipe = client.pipeline()
        for pkg, meta in entries:
            pipe.set(
                _build_registry_cache_key(pkg),
                json.dumps(meta),
                ex=REGISTRY_CACHE_TTL_SECONDS,
            )
        pipe.execute()
    except Exception as exc:
        logger.warning('Redis pipeline write failed for registry cache: %s', exc)


def _extract_npm_license(raw_license: object) -> str | None:
    """Normalize npm license strings, dicts, or legacy lists."""
    if isinstance(raw_license, str):
        return raw_license.strip() or None
    if isinstance(raw_license, dict):
        val = raw_license.get('type') or raw_license.get('name')
        return str(val).strip() if val else None
    if isinstance(raw_license, list):
        parts = [
            extracted
            for item in raw_license
            if (extracted := _extract_npm_license(item))
        ]
        return ', '.join(parts) if parts else None
    return None


def _extract_pypi_license(info: dict) -> str | None:
    """Extract PyPI license from ``info.license``/``license_expression`` with classifier fallback."""
    direct = info.get('license_expression') or info.get('license')
    if isinstance(direct, str):
        cleaned = direct.strip()
        if cleaned and cleaned.lower() not in _UNKNOWN_LICENSE_VALUES and len(cleaned) <= 80 and '\n' not in cleaned:
            return cleaned

    classifiers = info.get('classifiers') or []
    if isinstance(classifiers, list):
        for clf in classifiers:
            if isinstance(clf, str) and clf.startswith('License ::'):
                segments = [seg.strip() for seg in clf.split('::') if seg.strip()]
                if segments:
                    candidate = segments[-1]
                    if candidate.lower() not in {'osi approved', 'other/proprietary license'}:
                        return candidate
                    if len(segments) >= 2:
                        return segments[-1]

    if isinstance(direct, str):
        first_line = direct.strip().splitlines()[0].strip() if direct.strip() else ''
        if first_line and first_line.lower() not in _UNKNOWN_LICENSE_VALUES:
            return first_line[:80]
    return None


def _parse_http_last_modified(raw_header: object) -> str | None:
    """Convert an HTTP Last-Modified header into an ISO-8601 UTC timestamp string."""
    if not isinstance(raw_header, str) or not raw_header.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw_header.strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _read_bounded_json(
    url: str,
    timeout: float,
    *,
    headers: dict | None = None,
    max_bytes: int = MAX_REGISTRY_RESPONSE_BYTES,
) -> tuple[dict | None, str | None]:
    """
    Fetch a JSON object from `url` while enforcing a strict byte ceiling so oversized
    packuments cannot exhaust the 512 MB container memory budget.

    Returns `(parsed_dict_or_None, iso_last_modified_or_None)`.
    """
    resp = None
    try:
        validate_outbound_url(url, allowed_hosts=ALLOWED_REGISTRY_HOSTS)
        try:
            resp = requests.get(
                url,
                timeout=timeout,
                headers=headers or {'Accept': 'application/json'},
                stream=True,
                allow_redirects=False,
            )
        except TypeError:
            try:
                resp = requests.get(
                    url,
                    timeout=timeout,
                    headers=headers or {'Accept': 'application/json'},
                    stream=True,
                )
            except TypeError:
                resp = requests.get(
                    url,
                    timeout=timeout,
                    headers=headers or {'Accept': 'application/json'},
                )
        ensure_no_redirect_response(resp)
        resp.raise_for_status()

        resp_headers = getattr(resp, 'headers', None)
        last_mod_raw = (
            resp_headers.get('last-modified')
            if isinstance(resp_headers, dict) or hasattr(resp_headers, 'get')
            else None
        )
        last_modified = _parse_http_last_modified(last_mod_raw)

        content_length = resp_headers.get('content-length') if hasattr(resp_headers, 'get') else None
        if isinstance(content_length, (str, int)):
            try:
                if int(content_length) > max_bytes:
                    logger.warning('Skipping oversized registry payload (%s bytes) for %s', content_length, url)
                    return None, None
            except ValueError:
                pass

        iter_fn = getattr(resp, 'iter_content', None)
        if callable(iter_fn):
            chunks: list[bytes] = []
            total = 0
            used_mock_json = False
            for chunk in iter_fn(chunk_size=65536):
                if not isinstance(chunk, (bytes, bytearray)):
                    used_mock_json = True
                    break
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    logger.warning('Aborted registry response exceeding %s bytes for %s', max_bytes, url)
                    return None, None
                chunks.append(bytes(chunk))
            if not used_mock_json and chunks:
                data = json.loads(b''.join(chunks).decode('utf-8', errors='replace'))
                return (data if isinstance(data, dict) else None), last_modified

        data = resp.json()
        return (data if isinstance(data, dict) else None), last_modified
    finally:
        close_fn = getattr(resp, 'close', None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _is_valid_package_name(package: str) -> bool:
    if not isinstance(package, str):
        return False
    cleaned = package.strip()
    if not cleaned or len(cleaned) > 214 or cleaned in ('.', '..') or '..' in cleaned:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in ('\\', '?', '#') for ch in cleaned):
        return False
    return True


def _fetch_npm_metadata(package: str, installed_version: str, timeout: float) -> dict | None:
    """
    Fetch package metadata from the lightweight npm `/latest` endpoint (fail-open).

    Supports both `/latest` single-version responses (~2-5 KB) and full packument
    objects (`dist-tags`, `versions`, `time`) for compatibility.
    """
    if not _is_valid_package_name(package):
        return None
    encoded = quote(package, safe='@')
    url = NPM_REGISTRY_URL.format(package=encoded)
    try:
        data, last_modified = _read_bounded_json(url, timeout, headers={'Accept': 'application/json'})
        if not data:
            return None
    except Exception as exc:
        logger.warning('npm registry lookup failed for %s: %s', package, exc)
        return None

    # Full packument format (e.g., cached mocks or explicit packuments)
    if isinstance(data.get('dist-tags'), dict) or isinstance(data.get('versions'), dict):
        dist_tags = data.get('dist-tags') or {}
        latest = dist_tags.get('latest') if isinstance(dist_tags, dict) else None
        if not isinstance(latest, str) or not latest.strip():
            latest = None

        time_map = data.get('time') or {}
        latest_date = time_map.get(latest) if isinstance(time_map, dict) and latest else None
        if not isinstance(latest_date, str):
            latest_date = last_modified

        versions_map = data.get('versions') or {}
        latest_meta = versions_map.get(latest) if isinstance(versions_map, dict) and latest else {}
        if not isinstance(latest_meta, dict):
            latest_meta = {}
        installed_meta = (
            versions_map.get(installed_version)
            if isinstance(versions_map, dict) and installed_version
            else {}
        )
        if not isinstance(installed_meta, dict):
            installed_meta = {}

        deprecated_val = (
            latest_meta.get('deprecated')
            or data.get('deprecated')
            or installed_meta.get('deprecated')
        )
        deprecated = bool(deprecated_val)
        license_val = _extract_npm_license(latest_meta.get('license') or data.get('license'))
    else:
        # Lightweight `/latest` payload
        latest = data.get('version')
        if not isinstance(latest, str) or not latest.strip():
            latest = None
        deprecated = bool(data.get('deprecated'))
        license_val = _extract_npm_license(data.get('license'))
        latest_date = last_modified

    return {
        'status': 'ok',
        'latestVersion': latest,
        'latestReleaseDate': latest_date,
        'deprecated': deprecated,
        'license': license_val,
    }


def _fetch_pypi_metadata(package: str, _installed_version: str, timeout: float) -> dict | None:
    """Fetch package metadata from the public PyPI JSON API with byte caps (fail-open)."""
    if not _is_valid_package_name(package):
        return None
    encoded = quote(package, safe='')
    url = PYPI_REGISTRY_URL.format(package=encoded)
    try:
        data, _ = _read_bounded_json(url, timeout, headers={'Accept': 'application/json'})
        if not data:
            return None
    except Exception as exc:
        logger.warning('PyPI registry lookup failed for %s: %s', package, exc)
        return None

    info = data.get('info') or {}
    if not isinstance(info, dict):
        info = {}

    latest = info.get('version')
    if not isinstance(latest, str) or not latest.strip():
        latest = None

    latest_date: str | None = None
    releases = data.get('releases') or {}
    if isinstance(releases, dict) and latest and isinstance(releases.get(latest), list) and releases[latest]:
        last_file = releases[latest][-1]
        if isinstance(last_file, dict):
            latest_date = last_file.get('upload_time_iso_8601') or last_file.get('upload_time')

    if not latest_date:
        urls = data.get('urls') or []
        if isinstance(urls, list) and urls and isinstance(urls[-1], dict):
            latest_date = urls[-1].get('upload_time_iso_8601') or urls[-1].get('upload_time')

    if not isinstance(latest_date, str):
        latest_date = None

    return {
        'status': 'ok',
        'latestVersion': latest,
        'latestReleaseDate': latest_date,
        'deprecated': bool(info.get('yanked')),
        'license': _extract_pypi_license(info),
    }


def _fetch_registry_metadata(pkg: dict, timeout: float) -> dict | None:
    """Dispatch a single package registry lookup by ecosystem."""
    if pkg['ecosystem'] == 'npm':
        return _fetch_npm_metadata(pkg['package'], pkg['version'], timeout)
    if pkg['ecosystem'] == 'PyPI':
        return _fetch_pypi_metadata(pkg['package'], pkg['version'], timeout)
    return None


def _parse_semver_tuple(version: str) -> tuple[tuple[int, int, int], bool] | None:
    """Parse a version string into ``((major, minor, patch), is_prerelease)``."""
    if not version or not isinstance(version, str):
        return None
    match = _VERSION_CORE_RE.match(version.strip())
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    suffix = (match.group(4) or '').strip()
    is_prerelease = bool(suffix and re.match(r'^[-.]?(a|alpha|b|beta|rc|dev|pre)', suffix, re.IGNORECASE))
    return (major, minor, patch), is_prerelease


def _compute_version_delta(
    current_version: str,
    latest_version: str | None,
    status: str,
) -> tuple[str, int, int, int, str]:
    """Compute ``(behindType, majorBehind, minorBehind, patchBehind, suggestedUpgrade)``."""
    if status != 'ok':
        return 'unknown', 0, 0, 0, 'unavailable'

    cur_parsed = _parse_semver_tuple(current_version)
    lat_parsed = _parse_semver_tuple(latest_version or '')
    if cur_parsed is None or lat_parsed is None or not latest_version:
        return 'unknown', 0, 0, 0, 'unknown'

    (c_maj, c_min, c_pat), cur_pre = cur_parsed
    (l_maj, l_min, l_pat), _lat_pre = lat_parsed

    if (l_maj, l_min, l_pat) < (c_maj, c_min, c_pat):
        return 'up_to_date', 0, 0, 0, 'up_to_date'

    if (l_maj, l_min, l_pat) == (c_maj, c_min, c_pat):
        if cur_pre and not _lat_pre:
            return 'patch', 0, 0, 1, f'patch -> {latest_version}'
        return 'up_to_date', 0, 0, 0, 'up_to_date'

    if l_maj > c_maj:
        return (
            'major',
            l_maj - c_maj,
            0,
            0,
            f'major -> {latest_version} (Warning: major upgrade may contain breaking changes)',
        )
    if l_min > c_min:
        return 'minor', 0, l_min - c_min, 0, f'minor -> {latest_version}'
    return 'patch', 0, 0, l_pat - c_pat, f'patch -> {latest_version}'


def _compute_days_since_release(release_iso: str | None, now: datetime) -> int | None:
    """Return non-negative days elapsed since ``release_iso``, or ``None`` if invalid."""
    if not release_iso or not isinstance(release_iso, str):
        return None
    try:
        dt = datetime.fromisoformat(release_iso.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = now - dt.astimezone(timezone.utc)
    return max(0, delta.days)


def _compute_risk_rank(
    *,
    status: str,
    highest_severity: str | None,
    vuln_count: int,
    deprecated: bool,
    behind_type: str,
    major_behind: int,
    minor_behind: int,
    possibly_unmaintained: bool,
    license_unknown: bool,
) -> int:
    """Compute a monotonic numeric risk score (higher means higher risk)."""
    if status != 'ok' and vuln_count == 0:
        return 1

    rank = 0
    if highest_severity:
        rank += _SEVERITY_RISK_POINTS.get(highest_severity, 250)
        if vuln_count > 1:
            rank += min(vuln_count - 1, 5) * 50
    if deprecated:
        rank += 200
    if behind_type == 'major':
        rank += 100 + min(major_behind, 10) * 5
    elif behind_type == 'minor':
        rank += 40 + min(minor_behind, 10) * 2
    elif behind_type == 'patch':
        rank += 15
    if possibly_unmaintained:
        rank += 30
    if license_unknown:
        rank += 10
    return rank


def _compute_health_score_and_grade(packages: list[dict]) -> tuple[int, str]:
    """Compute overall repository dependency health score (0-100) and letter grade."""
    if not packages:
        return 100, 'A'

    vuln_deduction = 0.0
    deprecated_deduction = 0.0
    outdated_deduction = 0.0
    unmaintained_deduction = 0.0
    license_deduction = 0.0

    for pkg in packages:
        sev = pkg.get('highestSeverity')
        if sev:
            vuln_deduction += _SEVERITY_HEALTH_PENALTY.get(sev, 4.0)
        if pkg.get('deprecated'):
            deprecated_deduction += 10.0
        behind = pkg.get('behindType')
        if behind == 'major':
            outdated_deduction += 6.0
        elif behind == 'minor':
            outdated_deduction += 2.5
        elif behind == 'patch':
            outdated_deduction += 1.0
        if pkg.get('possiblyUnmaintained'):
            unmaintained_deduction += 4.0
        if pkg.get('licenseUnknown'):
            license_deduction += 1.5

    total_deduction = (
        min(60.0, vuln_deduction)
        + min(30.0, deprecated_deduction)
        + min(25.0, outdated_deduction)
        + min(16.0, unmaintained_deduction)
        + min(10.0, license_deduction)
    )
    score = max(0, min(100, round(100.0 - total_deduction)))

    if score >= 90:
        grade = 'A'
    elif score >= 80:
        grade = 'B'
    elif score >= 70:
        grade = 'C'
    elif score >= 55:
        grade = 'D'
    else:
        grade = 'F'
    return score, grade


def _build_markdown_report(
    *,
    health_score: int,
    grade: str,
    counts: dict,
    packages: list[dict],
    manifests_analyzed: int,
    cap_notice: str | None,
    dependency_status: str,
    dependency_message: str | None,
    budget_exceeded: bool,
) -> str:
    """Build a concise markdown summary of repository dependency health."""
    lines = [
        '## CodeSentinel Dependency Health Report',
        '',
        f'**Health Score:** {health_score}/100 (Grade **{grade}**)',
        f'**Manifests Analyzed:** {manifests_analyzed} | **Packages Checked:** {counts["totalPackages"]}',
        (
            f'**Summary:** {counts["vulnerableCount"]} vulnerable, '
            f'{counts["outdatedCount"]} outdated, '
            f'{counts["deprecatedCount"]} deprecated, '
            f'{counts["unmaintainedCount"]} possibly unmaintained, '
            f'{counts["unknownLicenseCount"]} unknown license, '
            f'{counts["unavailableCount"]} unavailable'
        ),
    ]

    if cap_notice:
        lines.extend(['', f'> {cap_notice}'])

    if budget_exceeded or (dependency_status != 'ok' and dependency_message):
        notice = dependency_message or 'Global scan time budget exceeded.'
        lines.extend(['', f'> Status ({dependency_status}): {notice}'])

    flagged = [p for p in packages if p['riskRank'] > 0][:15]
    if flagged:
        lines.extend(['', '### Highest-Risk Dependencies', ''])
        for pkg in flagged:
            flags: list[str] = []
            if pkg['vulnerabilityCount']:
                flags.append(f"{pkg['vulnerabilityCount']} vuln ({pkg['highestSeverity']})")
            if pkg['deprecated']:
                flags.append('deprecated')
            if pkg['behindType'] in {'major', 'minor', 'patch'}:
                flags.append(pkg['suggestedUpgrade'])
            if pkg['possiblyUnmaintained']:
                flags.append('possibly unmaintained')
            if pkg['licenseUnknown']:
                flags.append('unknown license')
            if pkg['status'] == 'unavailable':
                flags.append('registry unavailable')
            ver_label = pkg['version'] or 'unspecified'
            lines.append(
                f"- `{pkg['package']}@{ver_label}` ({pkg['ecosystem']}) "
                f"— {', '.join(flags)} (`{pkg['file']}:{pkg['line']}`)"
            )
    elif counts['totalPackages'] > 0:
        lines.extend(['', 'All analyzed dependencies are up to date with no known issues.'])
    elif manifests_analyzed == 0:
        lines.extend(['', 'No supported dependency manifests were found in this repository.'])
    else:
        lines.extend(['', 'Supported manifests were inspected, but no versioned packages were found.'])

    return '\n'.join(lines)


def _build_cap_notice(
    *,
    manifests_capped: bool,
    manifests_analyzed: int,
    packages_capped: bool,
    max_packages: int,
    total_unique: int,
) -> str | None:
    if packages_capped and manifests_capped:
        return (
            f'Analysis capped at {max_packages} of {total_unique} unique packages '
            f'and {manifests_analyzed} manifests.'
        )
    if packages_capped:
        return f'Analysis capped at {max_packages} of {total_unique} unique packages.'
    if manifests_capped:
        return f'Manifest discovery capped at {manifests_analyzed} manifests.'
    return None


def analyze_repo_dependencies(
    manifests: list[dict] | dict[str, str],
    *,
    manifests_capped: bool = False,
    max_packages: int = 150,
    global_budget_sec: float = 15.0,
    request_timeout_sec: float = 4.0,
    max_workers: int = 3,
    progress_cb: Callable[[int, str, str], None] | None = None,
) -> dict:
    """
    Analyze repository dependency health across parsed manifest files.

    Queries slim npm `/latest` and PyPI JSON endpoints concurrently (max 3 workers,
    4 MB response cap, 24h Redis pipeline cache, 15s default budget), runs OSV.dev
    batch vulnerability lookups, emits incremental progress updates, and returns
    partial results rather than failing if the time budget is exceeded.
    """
    start_time = time.monotonic()
    deadline = start_time + max(0.0, global_budget_sec)

    if isinstance(manifests, dict):
        valid_manifests = [
            {'path': path, 'content': content or ''}
            for path, content in manifests.items()
            if isinstance(path, str) and path
        ]
    else:
        valid_manifests = [m for m in (manifests or []) if isinstance(m, dict) and m.get('path')]
    parsed_entries: list[dict] = []
    for manifest in valid_manifests:
        parsed_entries.extend(
            parse_manifest_content(manifest['path'], manifest.get('content') or '')
        )

    manifests_analyzed = len(valid_manifests)
    packages, packages_capped, total_unique = _deduplicate_and_cap_packages(
        parsed_entries,
        max_packages=max_packages,
    )
    cap_notice = _build_cap_notice(
        manifests_capped=manifests_capped,
        manifests_analyzed=manifests_analyzed,
        packages_capped=packages_capped,
        max_packages=max_packages,
        total_unique=total_unique,
    )

    if not packages:
        elapsed_ms = round((time.monotonic() - start_time) * 1000, 2)
        empty_counts = {
            'totalPackages': 0,
            'vulnerableCount': 0,
            'outdatedCount': 0,
            'deprecatedCount': 0,
            'unmaintainedCount': 0,
            'unknownLicenseCount': 0,
            'unavailableCount': 0,
        }
        empty_msg = (
            None
            if manifests_analyzed > 0
            else (
                'No supported dependency manifests (package.json, package-lock.json, '
                'requirements.txt, pyproject.toml, poetry.lock) found.'
            )
        )
        return {
            'healthScore': 100,
            'grade': 'A',
            'counts': empty_counts,
            'packages': [],
            'dependencyStatus': 'ok',
            'dependencyMessage': empty_msg,
            'manifestsAnalyzed': manifests_analyzed,
            'manifestsCapped': manifests_capped,
            'packagesCapped': packages_capped,
            'capNotice': cap_notice,
            'budgetExceeded': False,
            'partial': bool(manifests_capped),
            'partialMessage': cap_notice,
            'scanTimeMs': elapsed_ms,
            'markdownReport': _build_markdown_report(
                health_score=100,
                grade='A',
                counts=empty_counts,
                packages=[],
                manifests_analyzed=manifests_analyzed,
                cap_notice=cap_notice,
                dependency_status='ok',
                dependency_message=None,
                budget_exceeded=False,
            ),
        }

    registry_by_idx: dict[int, dict] = _read_registry_cache(packages)
    miss_indices = [idx for idx in range(len(packages)) if idx not in registry_by_idx]

    budget_exceeded = False
    to_cache: list[tuple[dict, dict]] = []
    total_pkgs = len(packages)
    checked_done = len(registry_by_idx)

    def _emit_check_progress(done_count: int) -> None:
        if progress_cb and total_pkgs > 0:
            pct = 55 + int(min(15, round((done_count / total_pkgs) * 15)))
            progress_cb(pct, 'analyzing', f'Checking {done_count} of {total_pkgs} packages...')

    if miss_indices:
        _emit_check_progress(checked_done)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            budget_exceeded = True
        else:
            worker_count = max(1, min(max_workers, len(miss_indices)))
            pool = ThreadPoolExecutor(max_workers=worker_count)
            future_to_idx: dict = {}
            last_progress_at = checked_done
            try:
                per_req_timeout = min(request_timeout_sec, max(0.1, remaining))
                future_to_idx = {
                    pool.submit(_fetch_registry_metadata, packages[idx], per_req_timeout): idx
                    for idx in miss_indices
                }
                for future in as_completed(future_to_idx, timeout=remaining):
                    idx = future_to_idx[future]
                    meta = future.result()
                    if meta and meta.get('status') == 'ok':
                        registry_by_idx[idx] = meta
                        to_cache.append((packages[idx], meta))
                    checked_done += 1
                    if checked_done - last_progress_at >= 5 or checked_done == total_pkgs:
                        last_progress_at = checked_done
                        _emit_check_progress(checked_done)
                    if time.monotonic() >= deadline:
                        budget_exceeded = True
                        break
            except TimeoutError:
                budget_exceeded = True
                for fut, idx in future_to_idx.items():
                    if fut.done() and not fut.cancelled() and idx not in registry_by_idx:
                        try:
                            meta = fut.result(timeout=0)
                            if meta and meta.get('status') == 'ok':
                                registry_by_idx[idx] = meta
                                to_cache.append((packages[idx], meta))
                        except Exception:
                            pass
                    elif not fut.done():
                        fut.cancel()
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    if to_cache:
        _write_registry_cache(to_cache)

    osv_packages = [pkg for pkg in packages if pkg.get('version')]
    remaining_for_osv = deadline - time.monotonic()
    osv_findings: list[dict] = []
    osv_status = 'ok'
    osv_message: str | None = None

    if osv_packages:
        if remaining_for_osv <= 0:
            budget_exceeded = True
            osv_status = 'unavailable'
            osv_message = 'Dependency scan budget exceeded'
        else:
            if progress_cb:
                progress_cb(
                    72,
                    'checking_advisories',
                    f'Checking {len(osv_packages)} packages against OSV.dev advisories...',
                )
            osv_timeout = min(max(request_timeout_sec, 5.0), max(0.5, remaining_for_osv))
            osv_findings, osv_status, osv_message = query_osv_batch(osv_packages, timeout=osv_timeout)

    vulns_by_pkg: dict[tuple[str, str, str], list[dict]] = {}
    for finding in osv_findings:
        key = (finding['ecosystem'], finding['package'].lower(), finding['version'])
        vulns_by_pkg.setdefault(key, []).append({
            'id': finding.get('id'),
            'severity': finding.get('severity', 'high'),
            'summary': finding.get('summary', ''),
            'fixedVersion': finding.get('fixedVersion'),
            'aliases': finding.get('aliases', []),
        })

    now = datetime.now(timezone.utc)
    analyzed_packages: list[dict] = []

    for idx, pkg in enumerate(packages):
        meta = registry_by_idx.get(idx)
        status = 'ok' if meta and meta.get('status') == 'ok' else 'unavailable'
        latest_version = meta.get('latestVersion') if status == 'ok' else None
        latest_release_date = meta.get('latestReleaseDate') if status == 'ok' else None
        deprecated = bool(meta.get('deprecated')) if status == 'ok' else False
        raw_license = meta.get('license') if status == 'ok' else None

        if status == 'ok':
            cleaned_lic = (raw_license or '').strip()
            license_unknown = cleaned_lic.lower() in _UNKNOWN_LICENSE_VALUES
            license_display = 'UNKNOWN' if license_unknown else cleaned_lic
        else:
            license_unknown = False
            license_display = None

        behind_type, major_behind, minor_behind, patch_behind, suggested_upgrade = _compute_version_delta(
            pkg.get('version', ''),
            latest_version,
            status,
        )
        days_since = _compute_days_since_release(latest_release_date, now) if status == 'ok' else None
        possibly_unmaintained = bool(
            days_since is not None and days_since > UNMAINTAINED_DAYS_THRESHOLD
        )

        pkg_vulns = vulns_by_pkg.get(
            (pkg['ecosystem'], pkg['package'].lower(), pkg.get('version', '')),
            [],
        )
        highest_severity: str | None = None
        if pkg_vulns:
            highest_severity = max(
                (v.get('severity', 'low') for v in pkg_vulns),
                key=lambda s: _SEVERITY_ORDER.get(s, 0),
            )

        risk_rank = _compute_risk_rank(
            status=status,
            highest_severity=highest_severity,
            vuln_count=len(pkg_vulns),
            deprecated=deprecated,
            behind_type=behind_type,
            major_behind=major_behind,
            minor_behind=minor_behind,
            possibly_unmaintained=possibly_unmaintained,
            license_unknown=license_unknown,
        )

        analyzed_packages.append({
            'ecosystem': pkg['ecosystem'],
            'package': pkg['package'],
            'version': pkg.get('version', ''),
            'isPinned': bool(pkg.get('isPinned', False)),
            'source': pkg.get('source', 'manifest'),
            'file': pkg['file'],
            'line': pkg['line'],
            'status': status,
            'latestVersion': latest_version,
            'latestReleaseDate': latest_release_date,
            'daysSinceRelease': days_since,
            'possiblyUnmaintained': possibly_unmaintained,
            'deprecated': deprecated,
            'license': license_display,
            'licenseUnknown': license_unknown,
            'behindType': behind_type,
            'majorBehind': major_behind,
            'minorBehind': minor_behind,
            'patchBehind': patch_behind,
            'suggestedUpgrade': suggested_upgrade,
            'vulnerabilities': pkg_vulns,
            'vulnerabilityCount': len(pkg_vulns),
            'highestSeverity': highest_severity,
            'riskRank': risk_rank,
        })

    analyzed_packages.sort(
        key=lambda item: (-item['riskRank'], item['ecosystem'], item['package'].lower())
    )

    counts = {
        'totalPackages': len(analyzed_packages),
        'vulnerableCount': sum(1 for p in analyzed_packages if p['vulnerabilityCount'] > 0),
        'outdatedCount': sum(
            1 for p in analyzed_packages if p['behindType'] in {'patch', 'minor', 'major'}
        ),
        'deprecatedCount': sum(1 for p in analyzed_packages if p['deprecated']),
        'unmaintainedCount': sum(1 for p in analyzed_packages if p['possiblyUnmaintained']),
        'unknownLicenseCount': sum(1 for p in analyzed_packages if p['licenseUnknown']),
        'unavailableCount': sum(1 for p in analyzed_packages if p['status'] == 'unavailable'),
    }

    health_score, grade = _compute_health_score_and_grade(analyzed_packages)

    if osv_status == 'unavailable' or counts['unavailableCount'] == counts['totalPackages']:
        dependency_status = 'unavailable'
        dependency_message = osv_message or 'Dependency registry checks unavailable'
    elif counts['unavailableCount'] > 0 or budget_exceeded:
        dependency_status = 'partial'
        dependency_message = (
            'Dependency scan budget exceeded; some registry checks are unavailable'
            if budget_exceeded
            else f"{counts['unavailableCount']} package registry lookup(s) unavailable"
        )
    else:
        dependency_status = 'ok'
        dependency_message = None

    checked_ok_count = counts['totalPackages'] - counts['unavailableCount']
    is_partial = bool(budget_exceeded or packages_capped or manifests_capped or dependency_status == 'partial')
    partial_message = None
    if budget_exceeded:
        partial_message = (
            f'Scanned {checked_ok_count} of {counts["totalPackages"]} packages; '
            'results truncated to stay within the free limit.'
        )
    elif cap_notice:
        partial_message = cap_notice
    elif dependency_status == 'partial':
        partial_message = dependency_message

    elapsed_ms = round((time.monotonic() - start_time) * 1000, 2)
    markdown_report = _build_markdown_report(
        health_score=health_score,
        grade=grade,
        counts=counts,
        packages=analyzed_packages,
        manifests_analyzed=manifests_analyzed,
        cap_notice=cap_notice,
        dependency_status=dependency_status,
        dependency_message=dependency_message,
        budget_exceeded=budget_exceeded,
    )

    return {
        'healthScore': health_score,
        'grade': grade,
        'counts': counts,
        'packages': analyzed_packages,
        'dependencyStatus': dependency_status,
        'dependencyMessage': dependency_message,
        'manifestsAnalyzed': manifests_analyzed,
        'manifestsCapped': manifests_capped,
        'packagesCapped': packages_capped,
        'capNotice': cap_notice,
        'budgetExceeded': budget_exceeded,
        'partial': is_partial,
        'partialMessage': partial_message,
        'scanTimeMs': elapsed_ms,
        'markdownReport': markdown_report,
    }
