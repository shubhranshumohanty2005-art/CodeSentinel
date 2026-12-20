# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Dependency manifest/lockfile parser and OSV.dev batch vulnerability client.

Extracts added or updated dependencies from unified diff hunks and queries the
OSV.dev batch API with a 24-hour Redis pipeline cache and fail-open behavior.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
import re
import tomllib
import requests

from apps.core.redis_client import get_redis
from apps.github_integration.url_safety import (
    ALLOWED_OSV_HOSTS,
    ensure_no_redirect_response,
    sanitize_cache_segment,
    validate_outbound_url,
    validate_vuln_id,
)

logger = logging.getLogger(__name__)

OSV_BATCH_URL = 'https://api.osv.dev/v1/querybatch'
OSV_VULN_URL = 'https://api.osv.dev/v1/vulns/{vuln_id}'
OSV_CACHE_TTL_SECONDS = 86400
MAX_VULN_DETAIL_FETCHES = 10

SUPPORTED_DEP_FILES = frozenset({
    'package.json',
    'package-lock.json',
    'requirements.txt',
    'pyproject.toml',
    'poetry.lock',
})

_REQ_LINE_RE = re.compile(
    r'^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:==|>=|<=|~=|!=|>|<)\s*([0-9][A-Za-z0-9.*+-]*)'
)
_PYPROJECT_PEP621_RE = re.compile(
    r'[\'"]([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:==|>=|<=|~=|!=|>|<)\s*([0-9][A-Za-z0-9.*+-]*)[\'"]'
)
_PYPROJECT_POETRY_RE = re.compile(
    r'^([A-Za-z0-9_.-]+)\s*=\s*[\'"][\^~>=<!]*\s*([0-9][A-Za-z0-9.*+-]*)[\'"]'
)
_POETRY_NAME_RE = re.compile(r'^name\s*=\s*[\'"]([^\'"]+)[\'"]')
_POETRY_VERSION_RE = re.compile(r'^version\s*=\s*[\'"]([0-9][^\'"]*)[\'"]')
_PKG_JSON_DEP_RE = re.compile(
    r'^\s*"([^"]+)"\s*:\s*"[\^~>=<]*\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.-]+)?)"'
)
_LOCK_NODE_MODULES_RE = re.compile(r'^\s*"(?:.+/)?node_modules/([^"]+)":\s*\{')
_LOCK_V1_PKG_RE = re.compile(r'^\s*"([^"]+)":\s*\{')
_LOCK_VERSION_RE = re.compile(r'^\s*"version":\s*"([0-9][^"]*)"')

_PKG_JSON_IGNORE_KEYS = frozenset({
    'version',
    'lockfileversion',
    'node',
    'npm',
    'pnpm',
    'yarn',
    'python',
    'engines',
    'license',
    'main',
    'module',
    'types',
})

_PKG_LOCK_IGNORE_KEYS = frozenset({
    'packages',
    'dependencies',
    'requires',
    'devDependencies',
    'peerDependencies',
    'optionalDependencies',
    'engines',
    'funding',
    'bin',
    'os',
    'cpu',
})


def is_dependency_file(file_path: str) -> bool:
    """Return True if ``file_path`` is a recognized dependency manifest or lockfile."""
    if not file_path:
        return False
    base = os.path.basename(file_path.replace('\\', '/').strip()).lower()
    if base in SUPPORTED_DEP_FILES:
        return True
    return base.startswith('requirements') and base.endswith('.txt')


def _clean_version(raw: str) -> str:
    """Normalize an extracted version string by stripping trailing operators/commas."""
    cleaned = raw.split(',', 1)[0].strip()
    return cleaned.lstrip('^~>=<! ')


def _parse_requirements_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    items: list[dict] = []
    for line_no, text, is_added in lines:
        if not is_added:
            continue
        stripped = text.split('#', 1)[0].split(';', 1)[0].strip()
        if not stripped or stripped.startswith('-'):
            continue
        match = _REQ_LINE_RE.match(stripped)
        if match:
            items.append({
                'ecosystem': 'PyPI',
                'package': match.group(1),
                'version': _clean_version(match.group(2)),
                'file': file_path,
                'line': line_no or 1,
            })
    return items


def _parse_pyproject_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    items: list[dict] = []
    for line_no, text, is_added in lines:
        if not is_added:
            continue
        stripped = text.split('#', 1)[0].strip()
        if not stripped:
            continue
        matched_pep621 = False
        for match in _PYPROJECT_PEP621_RE.finditer(stripped):
            matched_pep621 = True
            pkg = match.group(1)
            if pkg.lower() == 'python':
                continue
            items.append({
                'ecosystem': 'PyPI',
                'package': pkg,
                'version': _clean_version(match.group(2)),
                'file': file_path,
                'line': line_no or 1,
            })
        if not matched_pep621:
            match = _PYPROJECT_POETRY_RE.match(stripped)
            if match:
                pkg = match.group(1)
                if pkg.lower() not in {'python', 'version', 'requires-python'}:
                    items.append({
                        'ecosystem': 'PyPI',
                        'package': pkg,
                        'version': _clean_version(match.group(2)),
                        'file': file_path,
                        'line': line_no or 1,
                    })
    return items


def _parse_poetry_lock_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    items: list[dict] = []
    current_name: str | None = None
    pending_added_version: tuple[str, int] | None = None

    for line_no, text, is_added in lines:
        stripped = text.strip()
        if stripped == '[[package]]':
            current_name = None
            pending_added_version = None
            continue

        name_match = _POETRY_NAME_RE.match(stripped)
        if name_match:
            current_name = name_match.group(1)
            if pending_added_version is not None:
                ver, ver_line = pending_added_version
                items.append({
                    'ecosystem': 'PyPI',
                    'package': current_name,
                    'version': ver,
                    'file': file_path,
                    'line': ver_line,
                })
                pending_added_version = None
            continue

        ver_match = _POETRY_VERSION_RE.match(stripped)
        if ver_match and is_added:
            ver = _clean_version(ver_match.group(1))
            if current_name:
                items.append({
                    'ecosystem': 'PyPI',
                    'package': current_name,
                    'version': ver,
                    'file': file_path,
                    'line': line_no or 1,
                })
            else:
                pending_added_version = (ver, line_no or 1)
    return items


def _parse_package_json_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    items: list[dict] = []
    in_ignored_section = False

    for line_no, text, is_added in lines:
        lower = text.strip().lower()
        if re.match(r'^"(?:scripts|engines|eslintconfig|prettier|jest|babel)"\s*:\s*\{', lower):
            in_ignored_section = True
            continue
        if re.match(
            r'^"(?:dependencies|devdependencies|peerdependencies|optionaldependencies)"\s*:\s*\{',
            lower,
        ):
            in_ignored_section = False
            continue
        if lower.startswith('}'):
            in_ignored_section = False
            continue

        if not is_added or in_ignored_section:
            continue

        match = _PKG_JSON_DEP_RE.match(text)
        if match:
            pkg = match.group(1)
            if pkg.lower() in _PKG_JSON_IGNORE_KEYS:
                continue
            items.append({
                'ecosystem': 'npm',
                'package': pkg,
                'version': _clean_version(match.group(2)),
                'file': file_path,
                'line': line_no or 1,
            })
    return items


def _parse_package_lock_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    items: list[dict] = []
    current_pkg: str | None = None

    for line_no, text, is_added in lines:
        nm_match = _LOCK_NODE_MODULES_RE.match(text)
        if nm_match:
            current_pkg = nm_match.group(1)
            continue

        v1_match = _LOCK_V1_PKG_RE.match(text)
        if v1_match:
            candidate = v1_match.group(1)
            if candidate and candidate not in _PKG_LOCK_IGNORE_KEYS and not candidate.startswith('node_modules/'):
                current_pkg = candidate
            elif candidate == '':
                current_pkg = None
            continue

        ver_match = _LOCK_VERSION_RE.match(text)
        if ver_match and is_added and current_pkg:
            items.append({
                'ecosystem': 'npm',
                'package': current_pkg,
                'version': _clean_version(ver_match.group(1)),
                'file': file_path,
                'line': line_no or 1,
            })
            continue

        if text.strip().startswith('}'):
            current_pkg = None

    return items


def extract_dependencies_from_file_lines(
    file_path: str,
    lines: list[tuple[int | None, str, bool]],
) -> list[dict]:
    """
    Extract added dependency entries from parsed hunk lines for a single file.

    Each returned dict contains ``ecosystem``, ``package``, ``version``, ``file``, and ``line``.
    """
    if not file_path or not lines:
        return []
    base = os.path.basename(file_path.replace('\\', '/').strip()).lower()

    if base == 'requirements.txt' or (base.startswith('requirements') and base.endswith('.txt')):
        return _parse_requirements_lines(file_path, lines)
    if base == 'pyproject.toml':
        return _parse_pyproject_lines(file_path, lines)
    if base == 'poetry.lock':
        return _parse_poetry_lock_lines(file_path, lines)
    if base == 'package.json':
        return _parse_package_json_lines(file_path, lines)
    if base == 'package-lock.json':
        return _parse_package_lock_lines(file_path, lines)
    return []


_NPM_SKIP_PREFIXES = (
    'http://', 'https://', 'git+', 'git://', 'github:', 'gitlab:',
    'bitbucket:', 'file:', 'link:', 'portal:',
)
_NPM_SEMVER_RE = re.compile(r'(\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)')
_NPM_MAJOR_ONLY_RE = re.compile(r'^[\^~>=<v=\s]*(\d+)(?:\.[xX*])?(?:\.[xX*])?$')
_PEP508_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(.*)$')
_PEP508_VER_RE = re.compile(r'([0-9][0-9A-Za-z.*+-]*)')
_PKG_JSON_SECTIONS = (
    'dependencies',
    'devDependencies',
    'peerDependencies',
    'optionalDependencies',
)


def _normalize_npm_version(raw_ver: str) -> tuple[str, bool]:
    """Normalize an npm version/range string to ``(concrete_semver, is_pinned)``."""
    raw = raw_ver.strip()
    if not raw:
        return '', False
    lower = raw.lower()
    if lower.startswith(_NPM_SKIP_PREFIXES):
        return '', False
    if lower.startswith('workspace:'):
        raw = raw.split(':', 1)[1].strip()
        if not raw or raw in {'*', '^', '~'}:
            return '', False
    elif lower.startswith('npm:'):
        target = raw[4:].strip()
        if '@' in target[1:]:
            raw = target.rsplit('@', 1)[1].strip()
        else:
            return '', False

    if raw.lower() in {'*', 'latest', 'next', 'beta', 'alpha', 'canary', 'x'}:
        return '', False

    is_pinned = not any(tok in raw for tok in ('^', '~', '>', '<', '*', 'x', 'X', '||', ' '))
    match = _NPM_SEMVER_RE.search(raw)
    if match:
        return match.group(1), is_pinned
    major_match = _NPM_MAJOR_ONLY_RE.match(raw)
    if major_match:
        return f'{major_match.group(1)}.0.0', False
    return '', False


def _normalize_pep508_spec(spec: str) -> tuple[str, str, bool] | None:
    """Parse a PEP 508 requirement string into ``(package, version, is_pinned)``."""
    cleaned = spec.split('#', 1)[0].split(';', 1)[0].strip()
    if not cleaned or cleaned.startswith('-'):
        return None
    if ' @ ' in cleaned or '://' in cleaned:
        return None
    cleaned = re.split(r'\s+--|\s+-[A-Za-z]', cleaned, maxsplit=1)[0].strip()
    match = _PEP508_RE.match(cleaned)
    if not match:
        return None
    pkg = match.group(1)
    if pkg.lower() == 'python':
        return None
    rest = match.group(2).strip()
    if not rest:
        return pkg, '', False
    if rest[0] not in '=<>!~':
        return None
    first = rest.split(',', 1)[0].strip()
    ver_match = _PEP508_VER_RE.search(first)
    if not ver_match:
        return None
    raw_ver = ver_match.group(1)
    ver = re.sub(r'\.\*$', '', raw_ver)
    is_pinned = (
        first.startswith('==')
        and '.*' not in raw_ver
        and ',' not in rest
    )
    return pkg, ver, is_pinned


def _normalize_poetry_version(raw_ver: str) -> tuple[str, bool]:
    """Normalize a Poetry dependency constraint string to ``(version, is_pinned)``."""
    raw = raw_ver.strip()
    if not raw or raw in {'*', 'latest'}:
        return '', False
    first = raw.split(',', 1)[0].strip()
    is_pinned = not any(tok in raw for tok in ('^', '~', '>', '<', '*', ',', ' '))
    ver_match = _PEP508_VER_RE.search(first)
    if not ver_match:
        return '', False
    ver = re.sub(r'\.\*$', '', ver_match.group(1))
    return ver, is_pinned


def _build_json_key_line_map(content: str) -> dict[tuple[str, str], int]:
    """Map ``(section_name, key)`` and ``('*', key)`` to 1-based line numbers."""
    line_map: dict[tuple[str, str], int] = {}
    current_section = '*'
    section_re = re.compile(
        r'^\s*"(dependencies|devDependencies|peerDependencies|optionalDependencies)"\s*:\s*\{'
    )
    key_re = re.compile(r'^\s*"([^"]+)"\s*:')
    for idx, line in enumerate(content.splitlines(), 1):
        sec_match = section_re.match(line)
        if sec_match:
            current_section = sec_match.group(1)
            continue
        if line.strip().startswith('}'):
            current_section = '*'
            continue
        key_match = key_re.match(line)
        if key_match:
            key = key_match.group(1)
            line_map.setdefault((current_section, key), idx)
            line_map.setdefault(('*', key), idx)
    return line_map


def _parse_full_package_json(file_path: str, content: str) -> list[dict]:
    """Parse ``package.json`` using ``json.loads`` with fallback to line-based parsing."""
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        data = None

    if isinstance(data, dict):
        line_map = _build_json_key_line_map(content)
        items: list[dict] = []
        for section in _PKG_JSON_SECTIONS:
            deps_obj = data.get(section)
            if not isinstance(deps_obj, dict):
                continue
            for pkg, raw_ver in deps_obj.items():
                if not isinstance(pkg, str) or not isinstance(raw_ver, str):
                    continue
                ver, is_pinned = _normalize_npm_version(raw_ver)
                if not ver:
                    continue
                line_no = line_map.get((section, pkg)) or line_map.get(('*', pkg)) or 1
                items.append({
                    'ecosystem': 'npm',
                    'package': pkg,
                    'version': ver,
                    'file': file_path,
                    'line': line_no,
                    'isPinned': is_pinned,
                })
        return items

    lines = [(idx, line, True) for idx, line in enumerate(content.splitlines(), 1)]
    raw_lines = content.splitlines()
    parsed = _parse_package_json_lines(file_path, lines)
    for item in parsed:
        raw_line = raw_lines[item['line'] - 1] if 0 < item['line'] <= len(raw_lines) else ''
        item['isPinned'] = not any(tok in raw_line for tok in ('^', '~', '>', '<', '*'))
    return parsed


def _parse_full_package_lock(file_path: str, content: str) -> list[dict]:
    """Parse ``package-lock.json`` (v1/v2/v3) via ``json.loads`` with line-parser fallback."""
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        data = None

    if isinstance(data, dict):
        line_map: dict[str, int] = {}
        key_re = re.compile(r'^\s*"([^"]+)"\s*:\s*\{')
        for idx, line in enumerate(content.splitlines(), 1):
            match = key_re.match(line)
            if match:
                line_map.setdefault(match.group(1), idx)

        items: list[dict] = []
        seen: set[tuple[str, str]] = set()

        packages_obj = data.get('packages')
        if isinstance(packages_obj, dict) and packages_obj:
            # Prefer top-level node_modules/<pkg> entries before nested node_modules
            ordered_keys = sorted(
                packages_obj.keys(),
                key=lambda k: (k.count('node_modules/'), k),
            )
            for key in ordered_keys:
                if not key or 'node_modules/' not in key:
                    continue
                meta = packages_obj.get(key)
                if not isinstance(meta, dict) or meta.get('link') is True:
                    continue
                raw_ver = meta.get('version')
                if not isinstance(raw_ver, str) or not raw_ver.strip():
                    continue
                pkg_name = key.rsplit('node_modules/', 1)[-1]
                if not pkg_name:
                    continue
                ver = _clean_version(raw_ver)
                dedup_key = (pkg_name.lower(), ver)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                items.append({
                    'ecosystem': 'npm',
                    'package': pkg_name,
                    'version': ver,
                    'file': file_path,
                    'line': line_map.get(key) or line_map.get(pkg_name) or 1,
                    'isPinned': True,
                })

        if not items and isinstance(data.get('dependencies'), dict):
            def _walk_v1_deps(deps_dict: dict) -> None:
                for pkg_name, meta in deps_dict.items():
                    if not isinstance(meta, dict) or meta.get('bundled'):
                        continue
                    raw_ver = meta.get('version')
                    if isinstance(raw_ver, str) and raw_ver.strip():
                        ver = _clean_version(raw_ver)
                        dedup_key = (pkg_name.lower(), ver)
                        if dedup_key not in seen:
                            seen.add(dedup_key)
                            items.append({
                                'ecosystem': 'npm',
                                'package': pkg_name,
                                'version': ver,
                                'file': file_path,
                                'line': line_map.get(pkg_name) or 1,
                                'isPinned': True,
                            })
                    nested = meta.get('dependencies')
                    if isinstance(nested, dict):
                        _walk_v1_deps(nested)

            _walk_v1_deps(data['dependencies'])

        return items

    lines = [(idx, line, True) for idx, line in enumerate(content.splitlines(), 1)]
    parsed = _parse_package_lock_lines(file_path, lines)
    for item in parsed:
        item['isPinned'] = True
    return parsed


def _parse_full_requirements(file_path: str, content: str) -> list[dict]:
    """Parse a full ``requirements*.txt`` file supporting line continuations and markers."""
    logical_lines: list[tuple[int, str]] = []
    buffer = ''
    start_line = 1
    for idx, raw_line in enumerate(content.splitlines(), 1):
        stripped = raw_line.rstrip()
        if not buffer:
            start_line = idx
        if stripped.endswith('\\'):
            buffer += stripped[:-1] + ' '
            continue
        buffer += raw_line
        logical_lines.append((start_line, buffer))
        buffer = ''
    if buffer:
        logical_lines.append((start_line, buffer))

    items: list[dict] = []
    for line_no, text in logical_lines:
        parsed = _normalize_pep508_spec(text)
        if parsed is None:
            continue
        pkg, ver, is_pinned = parsed
        items.append({
            'ecosystem': 'PyPI',
            'package': pkg,
            'version': ver,
            'file': file_path,
            'line': line_no,
            'isPinned': is_pinned,
        })
    return items


def _find_pkg_line(lines: list[str], pkg: str) -> int:
    """Find the first 1-based line number mentioning ``pkg`` in a TOML file."""
    needle = pkg.lower()
    for idx, line in enumerate(lines, 1):
        if needle in line.lower():
            return idx
    return 1


def _parse_full_pyproject(file_path: str, content: str) -> list[dict]:
    """Parse ``pyproject.toml`` via ``tomllib`` with line-parser fallback."""
    try:
        data = tomllib.loads(content)
    except (tomllib.TOMLDecodeError, ValueError):
        data = None

    if isinstance(data, dict):
        raw_lines = content.splitlines()
        items: list[dict] = []

        def _add_pep508_list(entries: object) -> None:
            if not isinstance(entries, list):
                return
            for spec in entries:
                if not isinstance(spec, str):
                    continue
                parsed = _normalize_pep508_spec(spec)
                if parsed is None:
                    continue
                pkg, ver, is_pinned = parsed
                items.append({
                    'ecosystem': 'PyPI',
                    'package': pkg,
                    'version': ver,
                    'file': file_path,
                    'line': _find_pkg_line(raw_lines, pkg),
                    'isPinned': is_pinned,
                })

        def _add_poetry_dict(entries: object) -> None:
            if not isinstance(entries, dict):
                return
            for pkg, spec in entries.items():
                if not isinstance(pkg, str) or pkg.lower() == 'python':
                    continue
                raw_ver = spec if isinstance(spec, str) else (
                    spec.get('version', '') if isinstance(spec, dict) else ''
                )
                if not isinstance(raw_ver, str):
                    continue
                ver, is_pinned = _normalize_poetry_version(raw_ver)
                items.append({
                    'ecosystem': 'PyPI',
                    'package': pkg,
                    'version': ver,
                    'file': file_path,
                    'line': _find_pkg_line(raw_lines, pkg),
                    'isPinned': is_pinned,
                })

        project = data.get('project') or {}
        if isinstance(project, dict):
            _add_pep508_list(project.get('dependencies'))
            opt_deps = project.get('optional-dependencies')
            if isinstance(opt_deps, dict):
                for group_deps in opt_deps.values():
                    _add_pep508_list(group_deps)

        dep_groups = data.get('dependency-groups')
        if isinstance(dep_groups, dict):
            for group_deps in dep_groups.values():
                _add_pep508_list(group_deps)

        poetry = (data.get('tool') or {}).get('poetry') or {}
        if isinstance(poetry, dict):
            _add_poetry_dict(poetry.get('dependencies'))
            _add_poetry_dict(poetry.get('dev-dependencies'))
            groups = poetry.get('group')
            if isinstance(groups, dict):
                for group_cfg in groups.values():
                    if isinstance(group_cfg, dict):
                        _add_poetry_dict(group_cfg.get('dependencies'))

        return items

    lines = [(idx, line, True) for idx, line in enumerate(content.splitlines(), 1)]
    raw_lines = content.splitlines()
    parsed = _parse_pyproject_lines(file_path, lines)
    for item in parsed:
        raw_line = raw_lines[item['line'] - 1] if 0 < item['line'] <= len(raw_lines) else ''
        item['isPinned'] = '==' in raw_line and not any(tok in raw_line for tok in ('^', '~', '>', '<', '*'))
    return parsed


def _parse_full_poetry_lock(file_path: str, content: str) -> list[dict]:
    """Parse ``poetry.lock`` via ``tomllib`` with line-parser fallback."""
    try:
        data = tomllib.loads(content)
    except (tomllib.TOMLDecodeError, ValueError):
        data = None

    if isinstance(data, dict) and isinstance(data.get('package'), list):
        line_by_pkg: dict[str, int] = {}
        current_name: str | None = None
        for idx, raw_line in enumerate(content.splitlines(), 1):
            stripped = raw_line.strip()
            if stripped == '[[package]]':
                current_name = None
                continue
            name_match = _POETRY_NAME_RE.match(stripped)
            if name_match:
                current_name = name_match.group(1)
                line_by_pkg.setdefault(current_name.lower(), idx)
                continue
            if current_name and _POETRY_VERSION_RE.match(stripped):
                line_by_pkg[current_name.lower()] = idx

        items: list[dict] = []
        for entry in data['package']:
            if not isinstance(entry, dict):
                continue
            pkg = entry.get('name')
            ver = entry.get('version')
            if not isinstance(pkg, str) or not isinstance(ver, str) or not pkg or not ver:
                continue
            items.append({
                'ecosystem': 'PyPI',
                'package': pkg,
                'version': _clean_version(ver),
                'file': file_path,
                'line': line_by_pkg.get(pkg.lower(), 1),
                'isPinned': True,
            })
        return items

    lines = [(idx, line, True) for idx, line in enumerate(content.splitlines(), 1)]
    parsed = _parse_poetry_lock_lines(file_path, lines)
    for item in parsed:
        item['isPinned'] = True
    return parsed


def parse_manifest_content(file_path: str, content: str) -> list[dict]:
    """
    Extract all declared or resolved packages from full manifest/lockfile text.

    Supports ``package.json``, ``package-lock.json``, ``requirements*.txt``,
    ``pyproject.toml``, and ``poetry.lock``. Each returned dict contains
    ``ecosystem``, ``package``, ``version``, ``file``, ``line``, and ``isPinned``.
    """
    if not file_path or not content:
        return []
    base = os.path.basename(file_path.replace('\\', '/').strip()).lower()

    if base == 'package.json':
        return _parse_full_package_json(file_path, content)
    if base == 'package-lock.json':
        return _parse_full_package_lock(file_path, content)
    if base == 'requirements.txt' or (base.startswith('requirements') and base.endswith('.txt')):
        return _parse_full_requirements(file_path, content)
    if base == 'pyproject.toml':
        return _parse_full_pyproject(file_path, content)
    if base == 'poetry.lock':
        return _parse_full_poetry_lock(file_path, content)
    return []


def extract_dependencies_from_diff(diff_text: str) -> list[dict]:
    """Extract unique added ``(ecosystem, package, version)`` entries across a unified diff."""
    if not diff_text:
        return []

    current_file: str | None = None
    new_line_no = 0
    file_lines: list[tuple[int | None, str, bool]] = []
    collected: list[dict] = []
    hunk_re = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@')

    def _flush() -> None:
        if current_file and file_lines and is_dependency_file(current_file):
            collected.extend(extract_dependencies_from_file_lines(current_file, file_lines))

    for raw_line in diff_text.splitlines():
        if raw_line.startswith('diff --git '):
            _flush()
            file_lines = []
            parts = raw_line.split(' b/', 1)
            current_file = parts[1].strip() if len(parts) > 1 else None
            new_line_no = 0
            continue
        if raw_line.startswith('+++ '):
            target = raw_line[4:].strip()
            if target != '/dev/null':
                current_file = target[2:] if target.startswith('b/') else target
            continue
        if raw_line.startswith('--- '):
            continue

        hunk_match = hunk_re.match(raw_line)
        if hunk_match:
            new_line_no = int(hunk_match.group(1))
            continue

        if raw_line.startswith('+'):
            file_lines.append((new_line_no or 1, raw_line[1:], True))
            new_line_no += 1
        elif raw_line.startswith('-'):
            continue
        elif raw_line.startswith('\\ No newline'):
            continue
        else:
            content = raw_line[1:] if raw_line.startswith(' ') else raw_line
            file_lines.append((new_line_no or None, content, False))
            if new_line_no:
                new_line_no += 1

    _flush()
    return deduplicate_packages(collected)


def deduplicate_packages(packages: list[dict]) -> list[dict]:
    """Deduplicate dependency records by ``(ecosystem, package, version)`` keeping first location."""
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for pkg in packages:
        key = (pkg['ecosystem'], pkg['package'].lower(), pkg['version'])
        if key in seen:
            continue
        seen.add(key)
        unique.append(pkg)
    return unique


def _normalize_severity(vuln: dict) -> str:
    """Normalize OSV vulnerability severity to critical/high/medium/low."""
    db_spec = vuln.get('database_specific') or {}
    if isinstance(db_spec, dict):
        sev = str(db_spec.get('severity', '')).strip().upper()
        if sev == 'CRITICAL':
            return 'critical'
        if sev == 'HIGH':
            return 'high'
        if sev in {'MODERATE', 'MEDIUM'}:
            return 'medium'
        if sev == 'LOW':
            return 'low'

    for entry in vuln.get('severity') or []:
        if not isinstance(entry, dict):
            continue
        raw_score = str(entry.get('score', '')).strip()
        try:
            num = float(raw_score)
            if num >= 9.0:
                return 'critical'
            if num >= 7.0:
                return 'high'
            if num >= 4.0:
                return 'medium'
            return 'low'
        except ValueError:
            pass

    direct_sev = str(vuln.get('severity_level') or vuln.get('cvssSeverity') or '').strip().lower()
    if direct_sev in {'critical', 'high', 'medium', 'low'}:
        return direct_sev

    return 'high'


def _extract_fixed_version(vuln: dict, package_name: str) -> str | None:
    """Extract the earliest fixed version from OSV ``affected`` ranges if available."""
    if vuln.get('fixedVersion'):
        return str(vuln['fixedVersion'])

    fallback_fixed: str | None = None
    target_name = package_name.lower()

    for aff in vuln.get('affected') or []:
        if not isinstance(aff, dict):
            continue
        aff_pkg = ((aff.get('package') or {}).get('name') or '').lower()
        for rng in aff.get('ranges') or []:
            if not isinstance(rng, dict):
                continue
            for event in rng.get('events') or []:
                if isinstance(event, dict) and 'fixed' in event:
                    fixed = str(event['fixed'])
                    if aff_pkg == target_name:
                        return fixed
                    if fallback_fixed is None:
                        fallback_fixed = fixed
    return fallback_fixed


def _normalize_vuln(vuln: dict, package_name: str) -> dict:
    """Convert a raw OSV vulnerability dict into a compact normalized record."""
    summary = vuln.get('summary') or vuln.get('details') or ''
    if len(summary) > 200:
        summary = f'{summary[:197]}...'
    aliases = list(vuln.get('aliases') or [])
    return {
        'id': str(vuln.get('id', 'UNKNOWN')),
        'severity': _normalize_severity(vuln),
        'summary': summary,
        'fixedVersion': _extract_fixed_version(vuln, package_name),
        'aliases': aliases,
    }


def _needs_detail_fetch(vuln: dict) -> bool:
    """Return True if an OSV querybatch entry lacks summary, severity, and affected metadata."""
    return not any(k in vuln for k in ('summary', 'details', 'database_specific', 'affected', 'severity'))


def _fetch_vuln_detail(vuln_id: str, timeout: float) -> dict | None:
    """Fetch full OSV vulnerability details by ID; fails open returning None on error."""
    try:
        clean_id = validate_vuln_id(vuln_id)
        url = OSV_VULN_URL.format(vuln_id=clean_id)
        validate_outbound_url(url, allowed_hosts=ALLOWED_OSV_HOSTS)
        try:
            resp = requests.get(url, timeout=min(timeout, 3.0), allow_redirects=False)
        except TypeError:
            resp = requests.get(url, timeout=min(timeout, 3.0))
        ensure_no_redirect_response(resp)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning('OSV vuln detail fetch failed for %s: %s', vuln_id, exc)
        return None


def _build_cache_key(pkg: dict) -> str:
    eco = sanitize_cache_segment(pkg.get('ecosystem', ''))
    name = sanitize_cache_segment(pkg.get('package', ''), allow_slash=True, allow_at=True, max_len=214)
    ver = sanitize_cache_segment(pkg.get('version', ''))
    return f'osv:v1:{eco}:{name}:{ver}'


def _read_cached_vulns(packages: list[dict]) -> dict[int, list[dict]]:
    """Batch-read OSV cache entries using a single Redis pipeline round-trip (fail-open)."""
    try:
        client = get_redis()
    except Exception as exc:
        logger.warning('Redis client unavailable during OSV cache read: %s', exc)
        return {}
    if not client or not packages:
        return {}

    try:
        pipe = client.pipeline()
        for pkg in packages:
            pipe.get(_build_cache_key(pkg))
        raw_values = pipe.execute()
        hits: dict[int, list[dict]] = {}
        for idx, raw in enumerate(raw_values):
            if raw is None:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    hits[idx] = parsed
            except (TypeError, ValueError):
                continue
        return hits
    except Exception as exc:
        logger.warning('Redis pipeline read failed for OSV cache: %s', exc)
        return {}


def _write_cached_vulns(entries: list[tuple[dict, list[dict]]]) -> None:
    """Batch-write OSV results to Redis with a 24-hour TTL via pipeline (fail-open)."""
    if not entries:
        return
    try:
        client = get_redis()
    except Exception as exc:
        logger.warning('Redis client unavailable during OSV cache write: %s', exc)
        return
    if not client:
        return

    try:
        pipe = client.pipeline()
        for pkg, vulns in entries:
            pipe.set(_build_cache_key(pkg), json.dumps(vulns), ex=OSV_CACHE_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        logger.warning('Redis pipeline write failed for OSV cache: %s', exc)


def _attach_package_context(pkg: dict, vulns: list[dict]) -> list[dict]:
    """Attach file/line/package coordinates to normalized vulnerability records."""
    findings: list[dict] = []
    for vuln in vulns:
        vuln_id = vuln.get('id', 'UNKNOWN')
        aliases = list(vuln.get('aliases') or [])
        fixed_ver = vuln.get('fixedVersion')
        summary = vuln.get('summary', '')
        severity = vuln.get('severity', 'high')
        cve = next((a for a in (vuln_id, *aliases) if str(a).startswith('CVE-')), vuln_id)
        recommendation = (
            f"Upgrade {pkg['package']} to {fixed_ver} or newer."
            if fixed_ver
            else f"Review advisory {vuln_id} for {pkg['package']} and upgrade or mitigate."
        )
        findings.append({
            'id': vuln_id,
            'category': 'dependency',
            'ecosystem': pkg['ecosystem'],
            'package': pkg['package'],
            'version': pkg['version'],
            'severity': severity,
            'summary': summary,
            'fixedVersion': fixed_ver,
            'aliases': aliases,
            'cve': cve,
            'advisories': [vuln_id, *aliases],
            'vulnerabilities': [{
                'id': vuln_id,
                'severity': severity,
                'summary': summary,
                'fixedVersion': fixed_ver,
                'aliases': aliases,
            }],
            'recommendation': recommendation,
            'file': pkg['file'],
            'line': pkg['line'],
        })
    return findings


MAX_OSV_BATCH_SIZE = 500
MAX_OSV_QUERY_PACKAGES = 1000
MAX_OSV_RESPONSE_BYTES = 4 * 1024 * 1024


def _read_bounded_osv_json(resp, max_bytes: int = MAX_OSV_RESPONSE_BYTES) -> dict:
    """Parse an OSV HTTP JSON response within a strict byte ceiling."""
    headers = getattr(resp, 'headers', None)
    cl = headers.get('content-length') if hasattr(headers, 'get') else None
    if isinstance(cl, (str, int)):
        try:
            if int(cl) > max_bytes:
                raise ValueError(f'OSV payload too large ({cl} bytes)')
        except ValueError as exc:
            if 'OSV payload too large' in str(exc):
                raise

    iter_fn = getattr(resp, 'iter_content', None)
    if callable(iter_fn):
        chunks: list[bytes] = []
        total = 0
        used_mock = False
        for chunk in iter_fn(chunk_size=65536):
            if not isinstance(chunk, (bytes, bytearray)):
                used_mock = True
                break
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError('OSV payload exceeded maximum byte budget')
            chunks.append(bytes(chunk))
        if not used_mock and chunks:
            return json.loads(b''.join(chunks).decode('utf-8', errors='replace'))

    return resp.json()


def query_osv_batch(packages: list[dict], timeout: float = 5.0) -> tuple[list[dict], str, str | None]:
    """
    Query OSV.dev for known vulnerabilities across extracted packages.

    Uses Redis pipeline caching (``osv:v1:{ecosystem}:{package}:{version}``, 24h TTL),
    bounds batch sizes/payloads for 512 MB instances, and fails open cleanly.
    """
    unique_packages = deduplicate_packages(packages)
    if not unique_packages:
        return [], 'ok', None

    cached_by_idx = _read_cached_vulns(unique_packages)
    findings: list[dict] = []
    miss_indices: list[int] = []

    for idx, pkg in enumerate(unique_packages):
        if idx in cached_by_idx:
            findings.extend(_attach_package_context(pkg, cached_by_idx[idx]))
        else:
            miss_indices.append(idx)

    if not miss_indices:
        return findings, 'ok', None

    osv_truncated = len(miss_indices) > MAX_OSV_QUERY_PACKAGES
    target_miss_indices = miss_indices[:MAX_OSV_QUERY_PACKAGES]
    results: list[dict] = []

    for start in range(0, len(target_miss_indices), MAX_OSV_BATCH_SIZE):
        batch_indices = target_miss_indices[start:start + MAX_OSV_BATCH_SIZE]
        queries = [
            {
                'package': {
                    'ecosystem': unique_packages[idx]['ecosystem'],
                    'name': unique_packages[idx]['package'],
                },
                'version': unique_packages[idx]['version'],
            }
            for idx in batch_indices
        ]
        resp = None
        try:
            validate_outbound_url(OSV_BATCH_URL, allowed_hosts=ALLOWED_OSV_HOSTS)
            try:
                resp = requests.post(
                    OSV_BATCH_URL,
                    json={'queries': queries},
                    timeout=timeout,
                    stream=True,
                    allow_redirects=False,
                )
            except TypeError:
                try:
                    resp = requests.post(OSV_BATCH_URL, json={'queries': queries}, timeout=timeout, stream=True)
                except TypeError:
                    resp = requests.post(OSV_BATCH_URL, json={'queries': queries}, timeout=timeout)
            ensure_no_redirect_response(resp)
            resp.raise_for_status()
            payload = _read_bounded_osv_json(resp)
            batch_results = payload.get('results') or []
            results.extend(batch_results)
        except Exception as exc:
            logger.warning('OSV batch query failed (fail-open): %s', exc)
            return findings, 'unavailable', 'Dependency check unavailable'
        finally:
            close_fn = getattr(resp, 'close', None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    # Collect unique minimal vulnerability IDs that need detail enrichment
    detail_ids: list[str] = []
    seen_detail_ids: set[str] = set()
    for res in results:
        for vuln in (res or {}).get('vulns') or []:
            if isinstance(vuln, dict) and _needs_detail_fetch(vuln):
                vid = vuln.get('id')
                if vid and vid not in seen_detail_ids and len(detail_ids) < MAX_VULN_DETAIL_FETCHES:
                    seen_detail_ids.add(vid)
                    detail_ids.append(vid)

    details_by_id: dict[str, dict] = {}
    if detail_ids:
        with ThreadPoolExecutor(max_workers=min(5, len(detail_ids))) as pool:
            futures = {pool.submit(_fetch_vuln_detail, vid, timeout): vid for vid in detail_ids}
            for future in as_completed(futures):
                vid = futures[future]
                detail = future.result()
                if detail:
                    details_by_id[vid] = detail

    cache_entries: list[tuple[dict, list[dict]]] = []
    for pos, pkg_idx in enumerate(target_miss_indices):
        pkg = unique_packages[pkg_idx]
        raw_vulns = (results[pos] if pos < len(results) else {}).get('vulns') or []
        normalized_vulns: list[dict] = []
        for raw_vuln in raw_vulns:
            if not isinstance(raw_vuln, dict):
                continue
            vid = raw_vuln.get('id')
            enriched = details_by_id.get(vid, raw_vuln) if _needs_detail_fetch(raw_vuln) and vid else raw_vuln
            normalized_vulns.append(_normalize_vuln(enriched, pkg['package']))
        cache_entries.append((pkg, normalized_vulns))
        findings.extend(_attach_package_context(pkg, normalized_vulns))

    _write_cached_vulns(cache_entries)
    if osv_truncated:
        return findings, 'partial', f'Checked {MAX_OSV_QUERY_PACKAGES} of {len(miss_indices)} dependencies via OSV.'
    return findings, 'ok', None
