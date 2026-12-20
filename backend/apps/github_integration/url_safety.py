# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
SSRF protection, outbound URL allowlisting, and Redis/Firestore key sanitization helpers.
"""
import hashlib
import ipaddress
import re
import socket
from urllib.parse import quote, urlsplit

ALLOWED_GITHUB_HOSTS = frozenset({'api.github.com'})
ALLOWED_OSV_HOSTS = frozenset({'api.osv.dev'})
ALLOWED_REGISTRY_HOSTS = frozenset({'registry.npmjs.org', 'pypi.org'})
ALLOWED_AI_HOSTS = frozenset({
    'integrate.api.nvidia.com',
    'api.groq.com',
    'generativelanguage.googleapis.com',
})
ALLOWED_OUTBOUND_HOSTS = (
    ALLOWED_GITHUB_HOSTS
    | ALLOWED_OSV_HOSTS
    | ALLOWED_REGISTRY_HOSTS
    | ALLOWED_AI_HOSTS
)

_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
_CTRL_OR_WS_RE = re.compile(r'[\x00-\x20\x7f]')
_OWNER_REPO_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$')
_REF_SEG_RE = re.compile(r'^[A-Za-z0-9._~^-]{1,120}$')
_VULN_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,128}$')
_SAFE_UID_RE = re.compile(r'^[A-Za-z0-9._-]{1,128}$')


class SSRFValidationError(ValueError):
    """Raised when an outbound URL or host fails SSRF allowlist validation."""


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address is private, loopback, link-local, metadata, or reserved."""
    if getattr(ip_obj, 'ipv4_mapped', None) is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or getattr(ip_obj, 'is_site_local', False)
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def validate_resolved_ips(hostname: str) -> None:
    """Resolve `hostname` via DNS and reject any private, loopback, link-local, or reserved IP."""
    try:
        addr_info = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFValidationError(f'DNS resolution failed for outbound host "{hostname}"') from exc

    if not addr_info:
        raise SSRFValidationError(f'No DNS records resolved for outbound host "{hostname}"')

    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split('%', 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise SSRFValidationError(f'Invalid IP resolved for "{hostname}"') from exc
        if _is_forbidden_ip(ip_obj):
            raise SSRFValidationError(f'Blocked outbound resolution to non-public IP for "{hostname}"')


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_OUTBOUND_HOSTS,
    resolve_dns: bool = False,
) -> str:
    """
    Validate an outbound HTTP request URL against an explicit HTTPS-only hostname allowlist.

    Rejects non-HTTPS schemes, embedded credentials, non-443 ports, private/link-local/loopback
    IP literals, path traversal (`..`), control characters, and hostnames outside `allowed_hosts`.
    """
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise SSRFValidationError('Outbound URL must be a non-empty string within 2048 characters')
    if _CTRL_OR_WS_RE.search(url):
        raise SSRFValidationError('Outbound URL must not contain whitespace or control characters')

    parsed = urlsplit(url)
    if (parsed.scheme or '').lower() != 'https':
        raise SSRFValidationError('Only HTTPS outbound URLs are permitted')

    if parsed.username is not None or parsed.password is not None or '@' in (parsed.netloc or ''):
        raise SSRFValidationError('Outbound URL must not include embedded credentials')

    try:
        port = parsed.port
    except ValueError as exc:
        raise SSRFValidationError('Invalid port in outbound URL') from exc
    if port is not None and port != 443:
        raise SSRFValidationError(f'Non-standard port {port} is not permitted for outbound URLs')

    hostname = (parsed.hostname or '').strip().lower().rstrip('.')
    if not hostname:
        raise SSRFValidationError('Outbound URL is missing a valid hostname')

    if (
        hostname == 'localhost'
        or hostname.endswith('.localhost')
        or hostname.endswith('.local')
        or hostname.endswith('.internal')
    ):
        raise SSRFValidationError(f'Forbidden local/internal hostname: "{hostname}"')

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise SSRFValidationError('Outbound requests to private or reserved IP literals are forbidden')
        raise SSRFValidationError('Outbound requests to raw IP addresses are forbidden')

    if hostname not in allowed_hosts:
        raise SSRFValidationError(f'Outbound host "{hostname}" is not in the allowlist')

    path = parsed.path or ''
    if '\\' in path or any(seg == '..' for seg in path.split('/')):
        raise SSRFValidationError('Path traversal is not permitted in outbound URL')

    if resolve_dns:
        validate_resolved_ips(hostname)

    return url


def ensure_no_redirect_response(response, *, allow_304: bool = False) -> None:
    """Reject HTTP 3xx redirect responses (except optional 304 Not Modified)."""
    status = getattr(response, 'status_code', None)
    if isinstance(status, int) and 300 <= status < 400:
        if allow_304 and status == 304:
            return
        raise SSRFValidationError(f'Outbound HTTP redirect rejected (status {status})')


def validate_github_owner_or_repo(value: object, field_name: str = 'owner') -> str:
    """Validate a GitHub owner or repository name segment before URL interpolation."""
    if not isinstance(value, str):
        raise ValueError(f'Invalid GitHub {field_name}')
    cleaned = value.strip()
    if not _OWNER_REPO_RE.match(cleaned) or '..' in cleaned:
        raise ValueError(f'Invalid GitHub {field_name}')
    return cleaned


def validate_github_ref(ref: object, field_name: str = 'ref') -> str:
    """Validate a GitHub branch, tag, or commit SHA before URL interpolation."""
    if not isinstance(ref, str):
        raise ValueError(f'Invalid GitHub {field_name}')
    cleaned = ref.strip()
    if (
        not cleaned
        or len(cleaned) > 120
        or '..' in cleaned
        or '\\' in cleaned
        or cleaned.startswith('/')
        or cleaned.endswith('/')
        or _CTRL_OR_WS_RE.search(cleaned)
    ):
        raise ValueError(f'Invalid GitHub {field_name}')
    segments = cleaned.split('/')
    if any(not _REF_SEG_RE.match(seg) or seg in ('.', '..') for seg in segments):
        raise ValueError(f'Invalid GitHub {field_name}')
    return '/'.join(quote(seg, safe='._~^-') for seg in segments)


def validate_github_file_path(path: object) -> str:
    """Validate and percent-encode a repository file path before GitHub API interpolation."""
    if not isinstance(path, str):
        raise ValueError('Invalid GitHub file path')
    cleaned = path.strip()
    if (
        not cleaned
        or len(cleaned) > 500
        or cleaned.startswith('/')
        or cleaned.startswith('\\')
        or '\\' in cleaned
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError('Invalid GitHub file path')
    segments = cleaned.split('/')
    if any(seg in ('', '.', '..') for seg in segments):
        raise ValueError('Path traversal is not permitted in GitHub file path')
    return '/'.join(quote(seg, safe='._-~') for seg in segments)


def validate_vuln_id(vuln_id: object) -> str:
    """Validate an OSV vulnerability ID before interpolating into the OSV detail URL."""
    if not isinstance(vuln_id, str) or not _VULN_ID_RE.match(vuln_id) or '..' in vuln_id:
        raise ValueError('Invalid vulnerability ID')
    return vuln_id


def validate_safe_uid(uid: object) -> str:
    """Validate a user ID used in Firestore document paths and Redis keys."""
    if not isinstance(uid, str):
        raise ValueError('Invalid user identifier')
    cleaned = uid.strip()
    if not _SAFE_UID_RE.match(cleaned) or '..' in cleaned:
        raise ValueError('Invalid user identifier')
    return cleaned


def sanitize_cache_segment(
    value: object,
    *,
    allow_slash: bool = False,
    allow_at: bool = False,
    max_len: int = 128,
) -> str:
    """
    Validate or deterministically sanitize an untrusted cache key segment.

    Safe segments (matching standard identifier/branch/package characters without `..`,
    colons, globs, whitespace, or control chars) are returned unchanged to preserve
    stable cache keys. Unsafe segments are sanitized and suffixed with a SHA-256 digest.
    """
    raw = '' if value is None else str(value)
    extra = ''
    if allow_slash:
        extra += '/'
    if allow_at:
        extra += '@'
    allowed_re = re.compile(rf'^[A-Za-z0-9._+{re.escape(extra)}-]+$')

    if (
        raw
        and len(raw) <= max_len
        and '..' not in raw
        and not raw.startswith('/')
        and not raw.endswith('/')
        and '//' not in raw
        and allowed_re.match(raw)
    ):
        return raw

    digest = hashlib.sha256(raw.encode('utf-8', errors='replace')).hexdigest()[:12]
    safe_chars = re.sub(r'[^A-Za-z0-9._-]', '_', raw).strip('._-')[:32]
    return f'{safe_chars}_{digest}' if safe_chars else f'seg_{digest}'
