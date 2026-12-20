# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Pure-Python PR diff breaking-change detection engine.

Parses unified diffs into per-file hunks tracking removed and added lines,
detects breaking changes across symbols/signatures, HTTP APIs, database/config,
and package/contract files, performs bounded usage cross-checks across the PR
and repository tree, and generates a redacted markdown report.
"""
from dataclasses import dataclass, field
import os
import re
import time

from apps.ai.diff_utils import should_skip_file
from apps.security_scan.masking import redact_line_secrets

# ── File Classification ───────────────────────────────────────

_PY_EXTENSIONS = ('.py',)
_JS_EXTENSIONS = ('.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs')
_CODE_EXTENSIONS = _PY_EXTENSIONS + _JS_EXTENSIONS
_YAML_EXTENSIONS = ('.yaml', '.yml')
_JSON_EXTENSIONS = ('.json',)
_SQL_EXTENSIONS = ('.sql',)
_SOURCE_TREE_EXTENSIONS = _CODE_EXTENSIONS + ('.vue', '.svelte')

_SEVERITY_ORDER = {'Breaking': 0, 'Risky': 1, 'Info': 2}
_HTTP_METHODS = ('get', 'post', 'put', 'delete', 'patch', 'options', 'head')

# ── Pre-compiled Patterns ─────────────────────────────────────

_HUNK_HEADER_RE = re.compile(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$')
_GIT_DIFF_HEADER_RE = re.compile(r'^diff --git a/(.+?) b/(.+)$')

# Python symbols
_PY_DEF_RE = re.compile(r'^(?P<indent>[ \t]*)(?:async\s+)?def\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\((?P<rest>.*)$')
_PY_CLASS_RE = re.compile(r'^(?P<indent>[ \t]*)class\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b')
_PY_CONST_RE = re.compile(r'^(?P<name>[A-Z][A-Z0-9_]{1,})\s*(?::[^=]+)?=\s*(?P<val>.+)$')

# JS/TS symbols
_JS_FUNC_RE = re.compile(
    r'^(?P<indent>[ \t]*)(?P<exp>export\s+(?:default\s+)?)?(?:async\s+)?function\s+'
    r'(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\((?P<rest>.*)$'
)
_JS_ARROW_RE = re.compile(
    r'^(?P<indent>[ \t]*)(?P<exp>export\s+)?(?:const|let|var)\s+'
    r'(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:<[^>]*>)?\s*\((?P<rest>.*)$'
)
_JS_EXPORT_CLASS_RE = re.compile(
    r'^[ \t]*export\s+(?:default\s+)?class\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\b'
)
_JS_EXPORT_DECL_RE = re.compile(
    r'^[ \t]*export\s+(?:const|let|var|type|interface|enum)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\b'
)
_JS_CJS_EXPORT_RE = re.compile(
    r'^[ \t]*(?:module\.)?exports\.(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*='
)
_JS_NAMED_EXPORT_RE = re.compile(r'^[ \t]*export\s*\{([^}]+)\}')

# Return dict / object keys
_RETURN_DICT_START_RE = re.compile(r'\breturn\s*\{(.*)$')
_KEY_QUOTED_RE = re.compile(r'^[\'"]([A-Za-z0-9_.-]+)[\'"]\s*:')
_KEY_IDENT_RE = re.compile(r'^([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::|$)')

# HTTP APIs
_DJANGO_PATH_RE = re.compile(r'\b(?:re_)?(?:path|url)\(\s*r?[\'"]([^\'"]+)[\'"]')
_PY_ROUTE_DEC_RE = re.compile(
    r'@[A-Za-z_][A-Za-z0-9_.]*\.(route|get|post|put|delete|patch|options|head)\(\s*[\'"]([^\'"]+)[\'"]([^)]*)\)?'
)
_PY_ROUTE_METHODS_RE = re.compile(r'\bmethods\s*=\s*[\[\(]([^\]\)]+)[\]\)]')
_JS_ROUTE_RE = re.compile(
    r'\b(?:app|router|route|server|fastify)\.(get|post|put|delete|patch|all)\(\s*[\'"`]([^\'"`]+)[\'"`]'
)
_DJANGO_REQ_METHOD_DEC_RE = re.compile(r'@require_(GET|POST|safe|http_methods)\b(?:\(\s*\[([^\]]+)\]\s*\))?')
_SERIALIZER_FIELDS_RE = re.compile(r'\bfields\s*=\s*[\[\(]([^\]\)]*)[\]\)]?')
_TS_INTERFACE_START_RE = re.compile(
    r'^[ \t]*(?:export\s+)?(?:interface|type)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:=\s*)?\{'
)
_TS_PROP_RE = re.compile(r'^[ \t]*(?:readonly\s+)?(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\??\s*:')
_RESPONSE_OBJ_RE = re.compile(
    r'(?:Response|JsonResponse|jsonify|res\.json|res\.status\([^)]+\)\.json)\(\s*\{(.*)$'
)

# Database & Migrations
_MODEL_FIELD_RE = re.compile(
    r'^[ \t]*(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(?:models|db)\.'
    r'(?P<ftype>[A-Za-z0-9_]+Field|Column|ForeignKey|OneToOneField|ManyToManyField)\s*\('
)
_MIGRATION_OP_RE = re.compile(
    r'migrations\.(RemoveField|DeleteModel|AddField|RenameField|RenameModel)\s*\('
)
_MIGRATION_MODEL_ARG_RE = re.compile(r'\bmodel_name\s*=\s*[\'"]([^\'"]+)[\'"]')
_MIGRATION_NAME_ARG_RE = re.compile(r'\bname\s*=\s*[\'"]([^\'"]+)[\'"]')
_SQL_DROP_TABLE_RE = re.compile(r'\bDROP\s+TABLE\b(?:\s+IF\s+EXISTS)?\s+[`"\[]?([A-Za-z0-9_.]+)[`"\]]?', re.I)
_SQL_DROP_COL_RE = re.compile(r'\bDROP\s+COLUMN\b(?:\s+IF\s+EXISTS)?\s+[`"\[]?([A-Za-z0-9_]+)[`"\]]?', re.I)
_SQL_ADD_NOT_NULL_RE = re.compile(r'\bADD\s+(?:COLUMN\s+)?[`"\[]?([A-Za-z0-9_]+)[`"\]]?\s+[^;]*\bNOT\s+NULL\b', re.I)

# Environment & Config
_ENV_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (re.compile(r'os\.environ\[\s*[\'"]([A-Z][A-Z0-9_]*)[\'"]\s*\]'), True),
    (re.compile(r'os\.environ\.get\(\s*[\'"]([A-Z][A-Z0-9_]*)[\'"]\s*([,)])'), False),
    (re.compile(r'os\.getenv\(\s*[\'"]([A-Z][A-Z0-9_]*)[\'"]\s*([,)])'), False),
    (re.compile(r'process\.env\.([A-Z][A-Z0-9_]*)'), False),
    (re.compile(r'import\.meta\.env\.([A-Z][A-Z0-9_]*)'), False),
)
_DOTENV_KEY_RE = re.compile(r'^([A-Z][A-Z0-9_]*)\s*=(.*)$')

# Package & Contract Files
_PKG_ENTRYPOINT_RE = re.compile(r'^\s*"(main|exports|bin)"\s*:')
_PKG_DEP_RE = re.compile(r'^\s*"([^"]+)"\s*:\s*"([^"]+)"')
_REQ_TXT_RE = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*(?:==|>=|<=|~=|!=|>|<)\s*([^\s;#]+)')
_SEMVER_MAJOR_RE = re.compile(r'(?<!\d)(\d+)(?:\.\d+|(?:\.x))')
_YAML_KV_RE = re.compile(r'^([\'"]?[^:#]+?[\'"]?)\s*:\s*(.*)$')
_JSON_KV_RE = re.compile(r'^"([^"]+)"\s*:\s*(.*)$')


# ── Data Structures ───────────────────────────────────────────

@dataclass
class _Hunk:
    """Single diff hunk with line-level operations."""

    old_start: int
    new_start: int
    header_context: str
    entries: list[tuple[str, int | None, int | None, str]] = field(default_factory=list)


@dataclass
class _DiffFile:
    """Parsed unified diff data for one file."""

    file_path: str
    old_path: str = ''
    is_binary: bool = False
    is_deleted: bool = False
    is_new: bool = False
    hunks: list[_Hunk] = field(default_factory=list)


@dataclass
class _Param:
    """Parsed function parameter."""

    name: str
    has_default: bool = False
    default_val: str = ''
    is_vararg: bool = False
    is_kwarg: bool = False
    is_sep: bool = False


@dataclass
class _FuncDef:
    """Parsed function definition from a hunk stream."""

    name: str
    line_no: int
    params: list[_Param]
    sig_text: str
    has_diff_op: bool
    is_exported: bool = True


# ── Unified Diff Parser ───────────────────────────────────────

def _parse_unified_diff(diff_text: str) -> list[_DiffFile]:
    """Parse unified diff into per-file hunks tracking both old and new line numbers."""
    if not diff_text or not diff_text.strip():
        return []

    files: list[_DiffFile] = []
    current: _DiffFile | None = None
    current_hunk: _Hunk | None = None
    old_ln = 0
    new_ln = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith('diff --git '):
            m = _GIT_DIFF_HEADER_RE.match(raw_line)
            if m:
                old_p, new_p = m.group(1).strip(), m.group(2).strip()
            else:
                parts = raw_line.split(' b/', 1)
                new_p = parts[1].strip() if len(parts) > 1 else 'unknown'
                old_p = new_p
            current = _DiffFile(file_path=new_p, old_path=old_p)
            files.append(current)
            current_hunk = None
            continue

        if raw_line.startswith('Binary files ') and ' differ' in raw_line or raw_line == 'GIT binary patch':
            if current is not None:
                current.is_binary = True
            continue

        if raw_line.startswith('deleted file mode'):
            if current is not None:
                current.is_deleted = True
            continue

        if raw_line.startswith('new file mode'):
            if current is not None:
                current.is_new = True
            continue

        if raw_line.startswith('--- '):
            src = raw_line[4:].strip()
            if src == '/dev/null':
                if current is not None:
                    current.is_new = True
            else:
                clean = src[2:] if src.startswith('a/') else src
                if current is None:
                    current = _DiffFile(file_path=clean, old_path=clean)
                    files.append(current)
                else:
                    current.old_path = clean
            continue

        if raw_line.startswith('+++ '):
            dst = raw_line[4:].strip()
            if dst == '/dev/null':
                if current is not None:
                    current.is_deleted = True
                    if current.old_path:
                        current.file_path = current.old_path
            else:
                clean = dst[2:] if dst.startswith('b/') else dst
                if current is None:
                    current = _DiffFile(file_path=clean, old_path=clean)
                    files.append(current)
                else:
                    current.file_path = clean
            current_hunk = None
            continue

        if raw_line.startswith(('index ', 'similarity index', 'rename from', 'rename to')):
            continue

        hunk_m = _HUNK_HEADER_RE.match(raw_line)
        if hunk_m:
            if current is None:
                current = _DiffFile(file_path='unknown')
                files.append(current)
            old_ln = int(hunk_m.group(1))
            new_ln = int(hunk_m.group(2))
            current_hunk = _Hunk(
                old_start=old_ln,
                new_start=new_ln,
                header_context=hunk_m.group(3).strip(),
            )
            current.hunks.append(current_hunk)
            continue

        if current_hunk is None:
            continue

        if raw_line.startswith('+'):
            current_hunk.entries.append(('+', None, new_ln, raw_line[1:]))
            new_ln += 1
        elif raw_line.startswith('-'):
            current_hunk.entries.append(('-', old_ln, None, raw_line[1:]))
            old_ln += 1
        elif raw_line.startswith('\\ No newline'):
            continue
        else:
            content = raw_line[1:] if raw_line.startswith(' ') else raw_line
            current_hunk.entries.append((' ', old_ln, new_ln, content))
            old_ln += 1
            new_ln += 1

    return files


# ── Snippet & Finding Helpers ─────────────────────────────────

def _sanitize_snippet(text: str | None, max_len: int = 240) -> str:
    """Redact any secret-like tokens from a snippet and cap its length."""
    if not text:
        return ''
    cleaned = redact_line_secrets(' '.join(text.strip().splitlines()))
    if len(cleaned) > max_len:
        cleaned = f'{cleaned[:max_len - 3]}...'
    return cleaned


def _make_finding(
    *,
    rule_id: str,
    severity: str,
    category: str,
    title: str,
    file_path: str,
    line: int,
    before_snippet: str = '',
    after_snippet: str = '',
    affected: str = 'internal callers',
    migration_note: str = '',
    symbol: str | None = None,
) -> dict:
    """Build a normalized finding dictionary with redacted snippets."""
    return {
        'ruleId': rule_id,
        'severity': severity,
        'category': category,
        'title': title,
        'file': file_path,
        'line': max(1, line or 1),
        'beforeSnippet': _sanitize_snippet(before_snippet),
        'afterSnippet': _sanitize_snippet(after_snippet),
        'affected': affected,
        'migrationNote': migration_note,
        'symbol': symbol,
        'stillReferenced': False,
        'referencedIn': [],
    }


def _stream_lines(hunk: _Hunk, include_op: str) -> list[tuple[str, int, str]]:
    """Return `(op, line_no, text)` entries for 'before' ('-') or 'after' ('+') view of a hunk."""
    result: list[tuple[str, int, str]] = []
    for op, old_ln, new_ln, text in hunk.entries:
        if op == ' ':
            ln = new_ln if include_op == '+' else old_ln
            result.append((' ', ln or 1, text))
        elif op == include_op:
            ln = new_ln if include_op == '+' else old_ln
            result.append((op, ln or 1, text))
    return result


def _split_top_level(text: str, sep: str = ',') -> list[str]:
    """Split text by `sep` outside brackets and quotes."""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False

    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote is not None:
            buf.append(ch)
            if ch == '\\':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'", '`'):
            quote = ch
            buf.append(ch)
            continue
        if ch in ('(', '[', '{'):
            depth += 1
        elif ch in (')', ']', '}'):
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            part = ''.join(buf).strip()
            if part:
                items.append(part)
            buf.clear()
            continue
        buf.append(ch)

    tail = ''.join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _find_top_level_char(text: str, target: str) -> int:
    """Return index of first `target` at bracket/quote depth 0, or -1."""
    depth = 0
    quote: str | None = None
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if ch == '\\':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'", '`'):
            quote = ch
            continue
        if ch in ('(', '[', '{'):
            depth += 1
        elif ch in (')', ']', '}'):
            depth = max(0, depth - 1)
        elif ch == target and depth == 0:
            return idx
    return -1


def _extract_balanced_paren_body(
    stream: list[tuple[str, int, str]],
    start_idx: int,
    initial_rest: str,
) -> tuple[str, int, str, bool]:
    """Collect text inside `(...)` starting after the opening `(`."""
    depth = 1
    collected: list[str] = []
    any_diff = stream[start_idx][0] != ' '
    idx = start_idx
    fragment = initial_rest
    trailing = ''

    while True:
        quote: str | None = None
        escaped = False
        closed_at = -1
        for pos, ch in enumerate(fragment):
            if escaped:
                escaped = False
                continue
            if quote is not None:
                if ch == '\\':
                    escaped = True
                elif ch == quote:
                    quote = None
                continue
            if ch in ('"', "'", '`'):
                quote = ch
                continue
            if ch == '#':
                break
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    closed_at = pos
                    break
        if closed_at != -1:
            collected.append(fragment[:closed_at])
            trailing = fragment[closed_at + 1:]
            break
        collected.append(fragment)
        idx += 1
        if idx >= len(stream) or idx - start_idx > 25:
            break
        if stream[idx][0] != ' ':
            any_diff = True
        fragment = stream[idx][2]

    return ' '.join(part.strip() for part in collected if part.strip()), idx, trailing, any_diff


def _parse_params(raw_params: str, *, is_python: bool) -> list[_Param]:
    """Parse parameter list string into `_Param` objects."""
    if not raw_params.strip():
        return []
    params: list[_Param] = []
    tokens = _split_top_level(raw_params, ',')
    for idx, token in enumerate(tokens):
        if token in ('*', '/'):
            params.append(_Param(name=token, is_sep=True))
            continue
        if token.startswith('**'):
            name = token[2:].split(':', 1)[0].strip()
            params.append(_Param(name=f'**{name}', is_kwarg=True))
            continue
        if token.startswith('*') or token.startswith('...'):
            clean = token.lstrip('*.').split(':', 1)[0].strip()
            params.append(_Param(name=f'*{clean}', is_vararg=True))
            continue

        eq_idx = _find_top_level_char(token, '=')
        has_default = eq_idx != -1
        default_val = token[eq_idx + 1:].strip() if has_default else ''
        lhs = token[:eq_idx].strip() if has_default else token.strip()

        colon_idx = _find_top_level_char(lhs, ':')
        name_part = lhs[:colon_idx].strip() if colon_idx != -1 else lhs
        is_optional = False
        if not is_python and name_part.endswith('?'):
            name_part = name_part[:-1].strip()
            is_optional = True

        if is_python and idx == 0 and name_part in ('self', 'cls'):
            continue
        if not name_part:
            continue

        params.append(
            _Param(
                name=name_part,
                has_default=has_default or is_optional,
                default_val=default_val if has_default else ('optional' if is_optional else ''),
            )
        )
    return params


# ── Category A: Python & JS/TS Symbols & Signatures ───────────

def _extract_functions(stream: list[tuple[str, int, str]], *, is_python: bool) -> list[_FuncDef]:
    """Extract function definitions and their parameter lists from a hunk stream."""
    funcs: list[_FuncDef] = []
    i = 0
    while i < len(stream):
        op, line_no, text = stream[i]
        if is_python:
            m = _PY_DEF_RE.match(text)
            if m:
                name = m.group('name')
                raw_params, end_idx, _, any_diff = _extract_balanced_paren_body(stream, i, m.group('rest'))
                if not name.startswith('_'):
                    sig = f'def {name}({raw_params})'
                    funcs.append(
                        _FuncDef(
                            name=name,
                            line_no=line_no,
                            params=_parse_params(raw_params, is_python=True),
                            sig_text=sig,
                            has_diff_op=any_diff,
                            is_exported=True,
                        )
                    )
                i = end_idx + 1
                continue
        else:
            m = _JS_FUNC_RE.match(text)
            if m:
                name = m.group('name')
                is_exp = bool(m.group('exp'))
                raw_params, end_idx, _, any_diff = _extract_balanced_paren_body(stream, i, m.group('rest'))
                sig = f'{"export " if is_exp else ""}function {name}({raw_params})'
                funcs.append(
                    _FuncDef(
                        name=name,
                        line_no=line_no,
                        params=_parse_params(raw_params, is_python=False),
                        sig_text=sig,
                        has_diff_op=any_diff,
                        is_exported=is_exp,
                    )
                )
                i = end_idx + 1
                continue
            am = _JS_ARROW_RE.match(text)
            if am:
                name = am.group('name')
                is_exp = bool(am.group('exp'))
                raw_params, end_idx, trailing, any_diff = _extract_balanced_paren_body(stream, i, am.group('rest'))
                if '=>' in trailing or '=>' in text:
                    sig = f'{"export " if is_exp else ""}const {name} = ({raw_params}) =>'
                    funcs.append(
                        _FuncDef(
                            name=name,
                            line_no=line_no,
                            params=_parse_params(raw_params, is_python=False),
                            sig_text=sig,
                            has_diff_op=any_diff,
                            is_exported=is_exp,
                        )
                    )
                i = end_idx + 1
                continue
        i += 1
    return funcs


def _compare_signatures(file_path: str, before_fn: _FuncDef, after_fn: _FuncDef) -> list[dict]:
    """Compare parameter lists of before and after versions of the same function."""
    findings: list[dict] = []
    b_named = [p for p in before_fn.params if not p.is_sep and not p.is_vararg and not p.is_kwarg]
    a_named = [p for p in after_fn.params if not p.is_sep and not p.is_vararg and not p.is_kwarg]
    b_map = {p.name: p for p in b_named}
    a_map = {p.name: p for p in a_named}

    removed = [p.name for p in b_named if p.name not in a_map]
    b_stars = {p.name for p in before_fn.params if p.is_vararg or p.is_kwarg}
    a_stars = {p.name for p in after_fn.params if p.is_vararg or p.is_kwarg}
    removed_stars = sorted(b_stars - a_stars)
    if removed or removed_stars:
        all_removed = removed + removed_stars
        findings.append(_make_finding(
            rule_id='removed_parameter',
            severity='Breaking',
            category='symbol',
            title=f"Removed parameter(s) {', '.join(all_removed)} from '{before_fn.name}'",
            file_path=file_path,
            line=after_fn.line_no,
            before_snippet=before_fn.sig_text,
            after_snippet=after_fn.sig_text,
            affected='internal callers',
            migration_note=f"Update callers of '{before_fn.name}' to stop passing {', '.join(all_removed)}.",
            symbol=before_fn.name,
        ))

    common_b = [p.name for p in b_named if p.name in a_map]
    common_a = [p.name for p in a_named if p.name in b_map]
    if len(common_b) >= 2 and common_b != common_a:
        findings.append(_make_finding(
            rule_id='reordered_parameters',
            severity='Breaking',
            category='symbol',
            title=f"Reordered parameters in '{before_fn.name}'",
            file_path=file_path,
            line=after_fn.line_no,
            before_snippet=before_fn.sig_text,
            after_snippet=after_fn.sig_text,
            affected='internal callers',
            migration_note=(
                f"Positional arguments to '{before_fn.name}' shifted from "
                f"({', '.join(common_b)}) to ({', '.join(common_a)})."
            ),
            symbol=before_fn.name,
        ))

    for p in b_named:
        if p.name not in a_map:
            continue
        ap = a_map[p.name]
        if p.has_default and not ap.has_default:
            findings.append(_make_finding(
                rule_id='parameter_became_required',
                severity='Breaking',
                category='symbol',
                title=f"Parameter '{p.name}' in '{before_fn.name}' became required",
                file_path=file_path,
                line=after_fn.line_no,
                before_snippet=before_fn.sig_text,
                after_snippet=after_fn.sig_text,
                affected='internal callers',
                migration_note=f"Pass '{p.name}' explicitly at all call sites of '{before_fn.name}'.",
                symbol=before_fn.name,
            ))
        elif p.has_default and ap.has_default and p.default_val != ap.default_val:
            old_def = redact_line_secrets(p.default_val)
            new_def = redact_line_secrets(ap.default_val)
            findings.append(_make_finding(
                rule_id='changed_default_value',
                severity='Risky',
                category='symbol',
                title=(
                    f"Changed default value for '{p.name}' in '{before_fn.name}' "
                    f"({old_def} -> {new_def})"
                ),
                file_path=file_path,
                line=after_fn.line_no,
                before_snippet=before_fn.sig_text,
                after_snippet=after_fn.sig_text,
                affected='internal callers',
                migration_note=f"Verify callers relying on previous default '{old_def}' for '{p.name}'.",
                symbol=before_fn.name,
            ))

    added_req = [p.name for p in a_named if p.name not in b_map and not p.has_default]
    if added_req:
        findings.append(_make_finding(
            rule_id='added_required_parameter',
            severity='Breaking',
            category='symbol',
            title=f"Added required parameter(s) {', '.join(added_req)} to '{before_fn.name}'",
            file_path=file_path,
            line=after_fn.line_no,
            before_snippet=before_fn.sig_text,
            after_snippet=after_fn.sig_text,
            affected='internal callers',
            migration_note=f"Supply required argument(s) {', '.join(added_req)} when calling '{before_fn.name}'.",
            symbol=before_fn.name,
        ))

    added_opt = [p.name for p in a_named if p.name not in b_map and p.has_default]
    if added_opt:
        findings.append(_make_finding(
            rule_id='added_optional_parameter',
            severity='Info',
            category='symbol',
            title=f"Added optional parameter(s) {', '.join(added_opt)} to '{before_fn.name}'",
            file_path=file_path,
            line=after_fn.line_no,
            before_snippet=before_fn.sig_text,
            after_snippet=after_fn.sig_text,
            affected='internal callers',
            migration_note='Backward-compatible optional parameter addition.',
            symbol=before_fn.name,
        ))

    return findings


def _extract_brace_keys(
    stream: list[tuple[str, int, str]],
    start_re: re.Pattern[str],
    *,
    is_js: bool,
) -> list[tuple[int, set[str], str, bool]]:
    """Extract dict/object literal keys from blocks matching `start_re`."""
    results: list[tuple[int, set[str], str, bool]] = []
    i = 0
    while i < len(stream):
        op, line_no, text = stream[i]
        m = start_re.search(text)
        if not m:
            i += 1
            continue
        rest = m.group(1)
        depth = 1
        chunks: list[str] = []
        any_diff = op != ' '
        idx = i
        fragment = rest
        while True:
            quote: str | None = None
            escaped = False
            closed_at = -1
            for pos, ch in enumerate(fragment):
                if escaped:
                    escaped = False
                    continue
                if quote is not None:
                    if ch == '\\':
                        escaped = True
                    elif ch == quote:
                        quote = None
                    continue
                if ch in ('"', "'", '`'):
                    quote = ch
                    continue
                if ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        closed_at = pos
                        break
            if closed_at != -1:
                chunks.append(fragment[:closed_at])
                break
            chunks.append(fragment)
            idx += 1
            if idx >= len(stream) or idx - i > 30:
                break
            if stream[idx][0] != ' ':
                any_diff = True
            fragment = stream[idx][2]

        body = ' '.join(c.strip() for c in chunks if c.strip())
        keys: set[str] = set()
        for item in _split_top_level(body, ','):
            km = _KEY_QUOTED_RE.match(item)
            if km:
                keys.add(km.group(1))
            elif is_js:
                im = _KEY_IDENT_RE.match(item)
                if im:
                    keys.add(im.group(1))
        if keys:
            results.append((line_no, keys, f'{{{body}}}', any_diff))
        i = idx + 1
    return results


def _enclosing_symbol_from_hunk(hunk: _Hunk) -> str | None:
    """Infer enclosing function name from hunk header context if present."""
    if not hunk.header_context:
        return None
    m = re.search(r'\bdef\s+([A-Za-z_][A-Za-z0-9_]*)\b', hunk.header_context)
    if m and not m.group(1).startswith('_'):
        return m.group(1)
    jm = re.search(r'\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)\b', hunk.header_context)
    if jm:
        return jm.group(1)
    return None


def _extract_public_symbols(
    stream: list[tuple[str, int, str]],
    *,
    is_python: bool,
) -> dict[str, tuple[str, int, str, bool]]:
    """Collect public symbol definitions `(kind, line_no, snippet, has_diff_op)` keyed by name."""
    symbols: dict[str, tuple[str, int, str, bool]] = {}
    for op, line_no, text in stream:
        has_diff = op != ' '
        if is_python:
            dm = _PY_DEF_RE.match(text)
            if dm and not dm.group('name').startswith('_'):
                symbols[dm.group('name')] = ('function', line_no, text, has_diff)
                continue
            cm = _PY_CLASS_RE.match(text)
            if cm and not cm.group('name').startswith('_'):
                symbols[cm.group('name')] = ('class', line_no, text, has_diff)
                continue
            km = _PY_CONST_RE.match(text)
            if km:
                symbols[km.group('name')] = ('constant', line_no, text, has_diff)
        else:
            fm = _JS_FUNC_RE.match(text)
            if fm and fm.group('exp'):
                symbols[fm.group('name')] = ('function', line_no, text, has_diff)
                continue
            cm = _JS_EXPORT_CLASS_RE.match(text)
            if cm:
                symbols[cm.group('name')] = ('class', line_no, text, has_diff)
                continue
            dm = _JS_EXPORT_DECL_RE.match(text)
            if dm:
                symbols[dm.group('name')] = ('export', line_no, text, has_diff)
                continue
            cjs = _JS_CJS_EXPORT_RE.match(text)
            if cjs:
                symbols[cjs.group('name')] = ('export', line_no, text, has_diff)
                continue
            ne = _JS_NAMED_EXPORT_RE.match(text)
            if ne:
                for raw in ne.group(1).split(','):
                    part = raw.strip().split(' as ')[-1].strip()
                    if part and re.match(r'^[A-Za-z_$][A-Za-z0-9_$]*$', part):
                        symbols[part] = ('export', line_no, text, has_diff)
    return symbols


def _scan_code_symbols_and_signatures(diff_file: _DiffFile) -> list[dict]:
    """Scan Python or JS/TS file hunks for removed/renamed symbols, signature breaks, and return keys."""
    ext = os.path.splitext(diff_file.file_path.lower())[1]
    is_python = ext in _PY_EXTENSIONS
    findings: list[dict] = []

    all_before_syms: dict[str, tuple[str, int, str, int]] = {}
    all_after_syms: dict[str, tuple[str, int, str, int]] = {}

    for hunk_idx, hunk in enumerate(diff_file.hunks):
        b_stream = _stream_lines(hunk, '-')
        a_stream = _stream_lines(hunk, '+')

        b_syms = _extract_public_symbols(b_stream, is_python=is_python)
        a_syms = _extract_public_symbols(a_stream, is_python=is_python)
        for name, (kind, ln, snip, is_diff) in b_syms.items():
            if is_diff:
                all_before_syms[name] = (kind, ln, snip, hunk_idx)
        for name, (kind, ln, snip, _is_diff) in a_syms.items():
            all_after_syms[name] = (kind, ln, snip, hunk_idx)

        # Signature changes for functions present in both before & after of this hunk
        b_funcs = {fn.name: fn for fn in _extract_functions(b_stream, is_python=is_python)}
        a_funcs = {fn.name: fn for fn in _extract_functions(a_stream, is_python=is_python)}
        for fn_name, b_fn in b_funcs.items():
            a_fn = a_funcs.get(fn_name)
            if a_fn is not None and (b_fn.has_diff_op or a_fn.has_diff_op):
                findings.extend(_compare_signatures(diff_file.file_path, b_fn, a_fn))

        # Return dict / object key removals
        b_rets = _extract_brace_keys(b_stream, _RETURN_DICT_START_RE, is_js=not is_python)
        a_rets = _extract_brace_keys(a_stream, _RETURN_DICT_START_RE, is_js=not is_python)
        if b_rets and a_rets:
            enclosing = _enclosing_symbol_from_hunk(hunk)
            for (b_ln, b_keys, b_snip, b_diff), (a_ln, a_keys, a_snip, a_diff) in zip(
                b_rets, a_rets, strict=False,
            ):
                if not (b_diff or a_diff):
                    continue
                missing = sorted(b_keys - a_keys)
                if missing:
                    findings.append(_make_finding(
                        rule_id='removed_return_keys',
                        severity='Breaking',
                        category='symbol',
                        title=f"Removed return key(s): {', '.join(missing)}",
                        file_path=diff_file.file_path,
                        line=a_ln or b_ln,
                        before_snippet=b_snip,
                        after_snippet=a_snip,
                        affected='internal callers',
                        migration_note=f"Ensure callers no longer read key(s) {', '.join(missing)} from return dict.",
                        symbol=enclosing,
                    ))

    # Removed or renamed symbols across the whole file
    removed_by_hunk: dict[int, list[str]] = {}
    for name, (kind, _ln, _snip, h_idx) in all_before_syms.items():
        if name not in all_after_syms:
            removed_by_hunk.setdefault(h_idx, []).append(f'{kind}:{name}')

    added_by_hunk: dict[int, list[tuple[str, str, str]]] = {}
    for name, (kind, _, snip, h_idx) in all_after_syms.items():
        if name not in all_before_syms:
            added_by_hunk.setdefault(h_idx, []).append((name, kind, snip))

    used_added: set[tuple[int, str]] = set()
    for name, (kind, ln, snip, h_idx) in all_before_syms.items():
        if name in all_after_syms:
            continue
        if kind == 'constant' and _is_config_file(diff_file.file_path):
            continue
        same_kind_removed = [r for r in removed_by_hunk.get(h_idx, []) if r.startswith(f'{kind}:')]
        candidates = [
            item for item in added_by_hunk.get(h_idx, [])
            if item[1] == kind and (h_idx, item[0]) not in used_added
        ]
        if len(same_kind_removed) == 1 and len(candidates) == 1:
            new_name, _, new_snip = candidates[0]
            used_added.add((h_idx, new_name))
            findings.append(_make_finding(
                rule_id='renamed_symbol',
                severity='Risky',
                category='symbol',
                title=f"Renamed public {kind} '{name}' -> '{new_name}'",
                file_path=diff_file.file_path,
                line=ln,
                before_snippet=snip,
                after_snippet=new_snip,
                affected='internal callers',
                migration_note=f"Update references from '{name}' to '{new_name}' or keep a deprecation alias.",
                symbol=name,
            ))
        else:
            findings.append(_make_finding(
                rule_id='removed_symbol',
                severity='Risky',
                category='symbol',
                title=f"Removed public {kind} '{name}'",
                file_path=diff_file.file_path,
                line=ln,
                before_snippet=snip,
                after_snippet='',
                affected='internal callers',
                migration_note=f"Verify '{name}' has no remaining callers or restore a compatibility export.",
                symbol=name,
            ))

    return findings


# ── Category B: HTTP APIs ─────────────────────────────────────

def _extract_routes(
    stream: list[tuple[str, int, str]],
    *,
    is_python: bool,
) -> list[tuple[str, set[str], int, str, bool]]:
    """Extract `(route_path, methods_set, line_no, snippet, has_diff_op)` from a hunk stream."""
    routes: list[tuple[str, set[str], int, str, bool]] = []
    for op, line_no, text in stream:
        has_diff = op != ' '
        if is_python:
            pm = _PY_ROUTE_DEC_RE.search(text)
            if pm:
                verb = pm.group(1).lower()
                path = pm.group(2)
                extra = pm.group(3) or ''
                methods: set[str] = set()
                if verb == 'route':
                    mm = _PY_ROUTE_METHODS_RE.search(extra)
                    if mm:
                        methods = {m.strip().strip('\'"').upper() for m in mm.group(1).split(',') if m.strip()}
                    else:
                        methods = {'GET'}
                else:
                    methods = {verb.upper()}
                routes.append((path, methods, line_no, text, has_diff))
                continue
            dm = _DJANGO_PATH_RE.search(text)
            if dm:
                routes.append((dm.group(1), set(), line_no, text, has_diff))
        else:
            jm = _JS_ROUTE_RE.search(text)
            if jm:
                routes.append((jm.group(2), {jm.group(1).upper()}, line_no, text, has_diff))
    return routes


def _extract_ts_interfaces(stream: list[tuple[str, int, str]]) -> dict[str, tuple[int, set[str], str, bool]]:
    """Extract TypeScript interface/type property names from a hunk stream."""
    interfaces: dict[str, tuple[int, set[str], str, bool]] = {}
    i = 0
    while i < len(stream):
        op, line_no, text = stream[i]
        m = _TS_INTERFACE_START_RE.match(text)
        if not m:
            i += 1
            continue
        iface_name = m.group('name')
        props: set[str] = set()
        snippets = [text]
        any_diff = op != ' '
        depth = text.count('{') - text.count('}')
        idx = i + 1
        while depth > 0 and idx < len(stream) and idx - i <= 50:
            sub_op, _, sub_text = stream[idx]
            if sub_op != ' ':
                any_diff = True
            if depth == 1:
                pm = _TS_PROP_RE.match(sub_text)
                if pm:
                    props.add(pm.group('name'))
                    snippets.append(sub_text.strip())
            depth += sub_text.count('{') - sub_text.count('}')
            idx += 1
        interfaces[iface_name] = (line_no, props, ' '.join(snippets), any_diff)
        i = idx
    return interfaces


def _scan_http_apis(diff_file: _DiffFile) -> list[dict]:
    """Detect removed/renamed HTTP routes, HTTP method changes, and removed response fields."""
    ext = os.path.splitext(diff_file.file_path.lower())[1]
    is_python = ext in _PY_EXTENSIONS
    findings: list[dict] = []

    all_b_routes: dict[str, tuple[set[str], int, str, int]] = {}
    all_a_routes: dict[str, tuple[set[str], int, str, int]] = {}

    for h_idx, hunk in enumerate(diff_file.hunks):
        b_stream = _stream_lines(hunk, '-')
        a_stream = _stream_lines(hunk, '+')

        b_routes = _extract_routes(b_stream, is_python=is_python)
        a_routes = _extract_routes(a_stream, is_python=is_python)

        for path, methods, ln, snip, has_diff in b_routes:
            if has_diff:
                all_b_routes[path] = (methods, ln, snip, h_idx)
        for path, methods, ln, snip, _has_diff in a_routes:
            all_a_routes[path] = (methods, ln, snip, h_idx)

        # Check Django @require_GET / @require_POST / @require_http_methods changes
        if is_python:
            b_req_decs = [
                (ln, txt, _DJANGO_REQ_METHOD_DEC_RE.search(txt))
                for op, ln, txt in b_stream if op == '-' and _DJANGO_REQ_METHOD_DEC_RE.search(txt)
            ]
            a_req_decs = [
                (ln, txt, _DJANGO_REQ_METHOD_DEC_RE.search(txt))
                for op, ln, txt in a_stream if op == '+' and _DJANGO_REQ_METHOD_DEC_RE.search(txt)
            ]
            if b_req_decs and a_req_decs:
                b_ln, b_txt, bm = b_req_decs[0]
                a_ln, a_txt, am = a_req_decs[0]
                if bm and am and bm.group(0) != am.group(0):
                    findings.append(_make_finding(
                        rule_id='changed_http_method',
                        severity='Breaking',
                        category='api',
                        title=f"Changed HTTP method decorator ({bm.group(0)} -> {am.group(0)})",
                        file_path=diff_file.file_path,
                        line=a_ln,
                        before_snippet=b_txt,
                        after_snippet=a_txt,
                        affected='API clients',
                        migration_note='Update API clients calling this endpoint with the previous HTTP method.',
                    ))

        # Check DRF Serializer `fields = (...)` changes
        if is_python:
            b_fields_lines = [
                (ln, txt, _SERIALIZER_FIELDS_RE.search(txt))
                for op, ln, txt in b_stream if op == '-' and _SERIALIZER_FIELDS_RE.search(txt)
            ]
            a_fields_lines = [
                (ln, txt, _SERIALIZER_FIELDS_RE.search(txt))
                for op, ln, txt in a_stream if op == '+' and _SERIALIZER_FIELDS_RE.search(txt)
            ]
            if b_fields_lines and a_fields_lines:
                b_ln, b_txt, bm = b_fields_lines[0]
                a_ln, a_txt, am = a_fields_lines[0]
                b_set = {f.strip().strip('\'"') for f in bm.group(1).split(',') if f.strip().strip('\'"')}
                a_set = {f.strip().strip('\'"') for f in am.group(1).split(',') if f.strip().strip('\'"')}
                removed_fields = sorted(b_set - a_set)
                if removed_fields:
                    findings.append(_make_finding(
                        rule_id='removed_serializer_field',
                        severity='Breaking',
                        category='api',
                        title=f"Removed serializer response field(s): {', '.join(removed_fields)}",
                        file_path=diff_file.file_path,
                        line=a_ln,
                        before_snippet=b_txt,
                        after_snippet=a_txt,
                        affected='API clients',
                        migration_note=f"Clients expecting {', '.join(removed_fields)} in the payload will break.",
                    ))

        # Check explicit Response({...}) / JsonResponse({...}) / res.json({...}) key removals
        b_resps = _extract_brace_keys(b_stream, _RESPONSE_OBJ_RE, is_js=not is_python)
        a_resps = _extract_brace_keys(a_stream, _RESPONSE_OBJ_RE, is_js=not is_python)
        if b_resps and a_resps:
            for (b_ln, b_keys, b_snip, b_diff), (a_ln, a_keys, a_snip, a_diff) in zip(
                b_resps, a_resps, strict=False,
            ):
                if not (b_diff or a_diff):
                    continue
                removed_keys = sorted(b_keys - a_keys)
                if removed_keys:
                    findings.append(_make_finding(
                        rule_id='removed_response_field',
                        severity='Breaking',
                        category='api',
                        title=f"Removed API response field(s): {', '.join(removed_keys)}",
                        file_path=diff_file.file_path,
                        line=a_ln or b_ln,
                        before_snippet=b_snip,
                        after_snippet=a_snip,
                        affected='API clients',
                        migration_note=f"Preserve {', '.join(removed_keys)} or version the endpoint before removal.",
                    ))

        # Check TS interface / type property removals
        if not is_python:
            b_ifaces = _extract_ts_interfaces(b_stream)
            a_ifaces = _extract_ts_interfaces(a_stream)
            for iface_name, (b_ln, b_props, b_snip, b_diff) in b_ifaces.items():
                if iface_name not in a_ifaces:
                    continue
                a_ln, a_props, a_snip, a_diff = a_ifaces[iface_name]
                if not (b_diff or a_diff):
                    continue
                removed_props = sorted(b_props - a_props)
                if removed_props:
                    findings.append(_make_finding(
                        rule_id='removed_interface_field',
                        severity='Breaking',
                        category='api',
                        title=f"Removed field(s) {', '.join(removed_props)} from '{iface_name}'",
                        file_path=diff_file.file_path,
                        line=a_ln or b_ln,
                        before_snippet=b_snip,
                        after_snippet=a_snip,
                        affected='API clients',
                        migration_note=f"Update consumers of '{iface_name}' relying on {', '.join(removed_props)}.",
                        symbol=iface_name,
                    ))

    # Compare routes across the file for removals, renames, and HTTP method changes
    from difflib import SequenceMatcher

    added_routes_by_hunk: dict[int, list[tuple[str, str]]] = {}
    for path, (_, _, snip, h_idx) in all_a_routes.items():
        if path not in all_b_routes:
            added_routes_by_hunk.setdefault(h_idx, []).append((path, snip))

    used_route_targets: set[tuple[int, str]] = set()
    for path, (b_methods, b_ln, b_snip, h_idx) in all_b_routes.items():
        if path in all_a_routes:
            a_methods, a_ln, a_snip, _ = all_a_routes[path]
            removed_methods = sorted(b_methods - a_methods)
            if removed_methods:
                findings.append(_make_finding(
                    rule_id='changed_http_method',
                    severity='Breaking',
                    category='api',
                    title=(
                        f"Changed HTTP method on route '{path}' "
                        f"(removed {', '.join(removed_methods)})"
                    ),
                    file_path=diff_file.file_path,
                    line=a_ln,
                    before_snippet=b_snip,
                    after_snippet=a_snip,
                    affected='API clients',
                    migration_note=f"Keep {', '.join(removed_methods)} supported on '{path}' or migrate clients.",
                    symbol=path,
                ))
        else:
            candidates = [
                c for c in added_routes_by_hunk.get(h_idx, [])
                if (h_idx, c[0]) not in used_route_targets
            ]
            best_match: tuple[str, str] | None = None
            if len(candidates) == 1:
                cand_path, cand_snip = candidates[0]
                if SequenceMatcher(None, path, cand_path).ratio() >= 0.45:
                    best_match = (cand_path, cand_snip)
            elif candidates:
                scored = sorted(
                    ((SequenceMatcher(None, path, c[0]).ratio(), c) for c in candidates),
                    key=lambda item: item[0],
                    reverse=True,
                )
                if scored[0][0] >= 0.6:
                    best_match = scored[0][1]

            if best_match is not None:
                new_path, new_snip = best_match
                used_route_targets.add((h_idx, new_path))
                findings.append(_make_finding(
                    rule_id='renamed_http_route',
                    severity='Breaking',
                    category='api',
                    title=f"Renamed HTTP route '{path}' -> '{new_path}'",
                    file_path=diff_file.file_path,
                    line=b_ln,
                    before_snippet=b_snip,
                    after_snippet=new_snip,
                    affected='API clients',
                    migration_note=f"Add a redirect/alias from '{path}' to '{new_path}' during client rollout.",
                    symbol=path,
                ))
            else:
                findings.append(_make_finding(
                    rule_id='removed_http_route',
                    severity='Breaking',
                    category='api',
                    title=f"Removed HTTP route '{path}'",
                    file_path=diff_file.file_path,
                    line=b_ln,
                    before_snippet=b_snip,
                    after_snippet='',
                    affected='API clients',
                    migration_note=f"Deprecate '{path}' before removal or notify API consumers.",
                    symbol=path,
                ))

    return findings


# ── Category C: Database & Config ─────────────────────────────

def _is_migration_file(file_path: str) -> bool:
    """Return True if path looks like a Django migration file."""
    norm = file_path.replace('\\', '/').lower()
    return '/migrations/' in f'/{norm}' and norm.endswith('.py')


def _is_config_file(file_path: str) -> bool:
    """Return True if path is an env template or settings/config file."""
    base = os.path.basename(file_path.lower())
    if base.startswith('.env'):
        return True
    return base in ('settings.py', 'config.py', 'config.ts', 'config.js')


def _collect_paren_call(stream: list[tuple[str, int, str]], start_idx: int) -> tuple[str, int]:
    """Collect a multi-line call expression starting at `start_idx`."""
    depth = 0
    lines: list[str] = []
    idx = start_idx
    while idx < len(stream) and idx - start_idx <= 20:
        _, _, text = stream[idx]
        lines.append(text.strip())
        depth += text.count('(') - text.count(')')
        if depth <= 0 and '(' in ''.join(lines):
            break
        idx += 1
    return ' '.join(lines), idx


def _scan_database_and_config(diff_file: _DiffFile) -> list[dict]:
    """Detect model field removals, destructive migrations/SQL, and env/config changes."""
    findings: list[dict] = []
    path_lower = diff_file.file_path.lower()
    ext = os.path.splitext(path_lower)[1]
    is_migration = _is_migration_file(diff_file.file_path)
    is_sql = ext in _SQL_EXTENSIONS
    is_python = ext in _PY_EXTENSIONS
    is_code = ext in _CODE_EXTENSIONS
    is_cfg = _is_config_file(diff_file.file_path)
    is_dotenv = os.path.basename(path_lower).startswith('.env')

    # 1. Django migrations
    if is_migration:
        for hunk in diff_file.hunks:
            a_stream = _stream_lines(hunk, '+')
            i = 0
            while i < len(a_stream):
                op, line_no, text = a_stream[i]
                if op != '+':
                    i += 1
                    continue
                m = _MIGRATION_OP_RE.search(text)
                if not m:
                    i += 1
                    continue
                op_name = m.group(1)
                block, end_idx = _collect_paren_call(a_stream, i)
                model_m = _MIGRATION_MODEL_ARG_RE.search(block)
                name_m = _MIGRATION_NAME_ARG_RE.search(block)
                parts = (model_m.group(1) if model_m else '', name_m.group(1) if name_m else '')
                target = '.'.join(p for p in parts if p)

                if op_name == 'RemoveField':
                    findings.append(_make_finding(
                        rule_id='migration_remove_field',
                        severity='Breaking',
                        category='database',
                        title=f"Django migration RemoveField ({target or 'field'})",
                        file_path=diff_file.file_path,
                        line=line_no,
                        after_snippet=block,
                        affected='DB',
                        migration_note='Deploy code that stops reading this column before running RemoveField.',
                        symbol=name_m.group(1) if name_m else None,
                    ))
                elif op_name == 'DeleteModel':
                    findings.append(_make_finding(
                        rule_id='migration_delete_model',
                        severity='Breaking',
                        category='database',
                        title=f"Django migration DeleteModel ({target or 'model'})",
                        file_path=diff_file.file_path,
                        line=line_no,
                        after_snippet=block,
                        affected='DB',
                        migration_note='Ensure no running instances query this table before applying DeleteModel.',
                        symbol=name_m.group(1) if name_m else None,
                    ))
                elif op_name in ('RenameField', 'RenameModel'):
                    findings.append(_make_finding(
                        rule_id='migration_rename',
                        severity='Risky',
                        category='database',
                        title=f"Django migration {op_name} ({target or 'schema'})",
                        file_path=diff_file.file_path,
                        line=line_no,
                        after_snippet=block,
                        affected='DB, internal callers',
                        migration_note='Renaming tables/columns can break running pods during rolling deployments.',
                    ))
                elif op_name == 'AddField':
                    has_null = bool(re.search(r'\bnull\s*=\s*True\b', block))
                    has_default = bool(re.search(r'\bdefault\s*=', block))
                    if not has_null and not has_default:
                        findings.append(_make_finding(
                            rule_id='migration_non_null_add_field',
                            severity='Breaking',
                            category='database',
                            title=f"Non-null AddField without default or null=True ({target or 'field'})",
                            file_path=diff_file.file_path,
                            line=line_no,
                            after_snippet=block,
                            affected='DB',
                            migration_note='Add `null=True` or a `default=` value so existing rows do not fail.',
                        ))
                i = end_idx + 1

    # 2. SQL destructive statements (in .sql or migration RunSQL)
    if is_sql or is_migration:
        for hunk in diff_file.hunks:
            for op, _, new_ln, text in hunk.entries:
                if op != '+':
                    continue
                if _SQL_DROP_TABLE_RE.search(text):
                    findings.append(_make_finding(
                        rule_id='sql_drop_table',
                        severity='Breaking',
                        category='database',
                        title='SQL DROP TABLE statement in added lines',
                        file_path=diff_file.file_path,
                        line=new_ln or 1,
                        after_snippet=text,
                        affected='DB',
                        migration_note='Verify table is unused across all running services and backups exist.',
                    ))
                elif _SQL_DROP_COL_RE.search(text):
                    findings.append(_make_finding(
                        rule_id='sql_drop_column',
                        severity='Breaking',
                        category='database',
                        title='SQL DROP COLUMN statement in added lines',
                        file_path=diff_file.file_path,
                        line=new_ln or 1,
                        after_snippet=text,
                        affected='DB',
                        migration_note='Stop selecting/writing the column in application code before dropping it.',
                    ))
                elif _SQL_ADD_NOT_NULL_RE.search(text) and not re.search(r'\bDEFAULT\b', text, re.I):
                    findings.append(_make_finding(
                        rule_id='sql_add_not_null_column',
                        severity='Breaking',
                        category='database',
                        title='SQL ADD COLUMN NOT NULL without DEFAULT',
                        file_path=diff_file.file_path,
                        line=new_ln or 1,
                        after_snippet=text,
                        affected='DB',
                        migration_note='Provide a DEFAULT value or make the column nullable during rollout.',
                    ))

    # 3. Model field removals (non-migration Python files)
    if is_python and not is_migration:
        b_fields: dict[str, tuple[int, str, int]] = {}
        a_fields: dict[str, tuple[int, str, int]] = {}
        for h_idx, hunk in enumerate(diff_file.hunks):
            for op, old_ln, new_ln, text in hunk.entries:
                fm = _MODEL_FIELD_RE.match(text)
                if not fm:
                    continue
                fname = fm.group('name')
                if op == '-':
                    b_fields[fname] = (old_ln or 1, text, h_idx)
                elif op == '+':
                    a_fields[fname] = (new_ln or 1, text, h_idx)
        for fname, (ln, snip, _h_idx) in b_fields.items():
            if fname not in a_fields:
                findings.append(_make_finding(
                    rule_id='removed_model_field',
                    severity='Breaking',
                    category='database',
                    title=f"Removed model field '{fname}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='DB, internal callers',
                    migration_note=f"Ensure a migration and caller updates accompany removal of '{fname}'.",
                    symbol=fname,
                ))

    # 4. Env vars in code
    if is_code:
        b_envs: dict[str, tuple[int, str, int]] = {}
        a_envs: dict[str, tuple[int, str, int, bool]] = {}
        for h_idx, hunk in enumerate(diff_file.hunks):
            for op, old_ln, new_ln, text in hunk.entries:
                if op not in ('-', '+'):
                    continue
                for pat, is_strict in _ENV_PATTERNS:
                    for em in pat.finditer(text):
                        env_name = em.group(1)
                        if op == '-':
                            b_envs[env_name] = (old_ln or 1, text, h_idx)
                        else:
                            # If os.getenv('X') / os.environ.get('X') has ',', it has a fallback default
                            has_fallback = (len(em.groups()) >= 2 and em.group(2) == ',')
                            a_envs[env_name] = (new_ln or 1, text, h_idx, is_strict or (is_cfg and not has_fallback))

        added_by_hunk: dict[int, list[tuple[str, str]]] = {}
        for env_name, (_ln, snip, h_idx, _is_req) in a_envs.items():
            if env_name not in b_envs:
                added_by_hunk.setdefault(h_idx, []).append((env_name, snip))

        for env_name, (ln, snip, h_idx) in b_envs.items():
            if env_name in a_envs:
                continue
            candidates = added_by_hunk.get(h_idx, [])
            if len(candidates) == 1:
                new_env, new_snip = candidates[0]
                findings.append(_make_finding(
                    rule_id='renamed_env_var',
                    severity='Breaking',
                    category='database',
                    title=f"Renamed environment variable '{env_name}' -> '{new_env}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    after_snippet=new_snip,
                    affected='deploy config',
                    migration_note=f"Set '{new_env}' in all deployment environments before removing '{env_name}'.",
                ))
            else:
                findings.append(_make_finding(
                    rule_id='removed_env_var',
                    severity='Risky',
                    category='database',
                    title=f"Removed environment variable reference '{env_name}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='deploy config',
                    migration_note=f"Confirm '{env_name}' is no longer required by deployment configs.",
                ))

        for env_name, (ln, snip, h_idx, is_req) in a_envs.items():
            if env_name not in b_envs and is_req:
                # Skip if already reported as rename target
                if any(b_h == h_idx for _, (_, _, b_h) in b_envs.items() if len(added_by_hunk.get(b_h, [])) == 1):
                    continue
                findings.append(_make_finding(
                    rule_id='added_required_env_var',
                    severity='Risky',
                    category='database',
                    title=f"Added required environment variable '{env_name}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    after_snippet=snip,
                    affected='deploy config',
                    migration_note=f"Provision '{env_name}' in deployment secrets/environment before release.",
                ))

    # 5. .env.example / .env.template / settings.py config keys
    if is_dotenv:
        b_keys: dict[str, tuple[int, str, int]] = {}
        a_keys: dict[str, tuple[int, str, int]] = {}
        for h_idx, hunk in enumerate(diff_file.hunks):
            for op, old_ln, new_ln, text in hunk.entries:
                km = _DOTENV_KEY_RE.match(text.strip())
                if not km:
                    continue
                key = km.group(1)
                if op == '-':
                    b_keys[key] = (old_ln or 1, text, h_idx)
                elif op == '+':
                    a_keys[key] = (new_ln or 1, text, h_idx)

        added_cfg_by_hunk: dict[int, list[tuple[str, str]]] = {}
        for k, (_ln, snip, h_idx) in a_keys.items():
            if k not in b_keys:
                added_cfg_by_hunk.setdefault(h_idx, []).append((k, snip))

        for k, (ln, snip, h_idx) in b_keys.items():
            if k in a_keys:
                continue
            candidates = added_cfg_by_hunk.get(h_idx, [])
            if len(candidates) == 1:
                new_k, new_snip = candidates[0]
                findings.append(_make_finding(
                    rule_id='renamed_config_key',
                    severity='Breaking',
                    category='database',
                    title=f"Renamed config key '{k}' -> '{new_k}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    after_snippet=new_snip,
                    affected='deploy config',
                    migration_note=f"Update environment configs from '{k}' to '{new_k}'.",
                ))
            else:
                findings.append(_make_finding(
                    rule_id='removed_config_key',
                    severity='Risky',
                    category='database',
                    title=f"Removed config key '{k}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='deploy config',
                    migration_note=f"Verify whether '{k}' can be safely retired from deployment environments.",
                ))

        for k, (ln, snip, h_idx) in a_keys.items():
            if k not in b_keys:
                if any(b_h == h_idx for _, (_, _, b_h) in b_keys.items() if len(added_cfg_by_hunk.get(b_h, [])) == 1):
                    continue
                findings.append(_make_finding(
                    rule_id='added_config_key',
                    severity='Risky',
                    category='database',
                    title=f"Added new config key '{k}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    after_snippet=snip,
                    affected='deploy config',
                    migration_note=f"Add '{k}' to deployment environment configuration before deploying.",
                ))

    # 6. settings.py / config.py uppercase config key removals or value changes
    if is_cfg and is_python:
        b_settings: dict[str, tuple[int, str, str]] = {}
        a_settings: dict[str, tuple[int, str, str]] = {}
        for hunk in diff_file.hunks:
            for op, old_ln, new_ln, text in hunk.entries:
                sm = _PY_CONST_RE.match(text.strip())
                if not sm:
                    continue
                k, val = sm.group('name'), sm.group('val').strip()
                if op == '-':
                    b_settings[k] = (old_ln or 1, text, val)
                elif op == '+':
                    a_settings[k] = (new_ln or 1, text, val)

        for k, (ln, b_snip, b_val) in b_settings.items():
            if k in a_settings:
                a_ln, a_snip, a_val = a_settings[k]
                if b_val != a_val:
                    findings.append(_make_finding(
                        rule_id='changed_config_setting',
                        severity='Risky',
                        category='database',
                        title=f"Changed config setting '{k}'",
                        file_path=diff_file.file_path,
                        line=a_ln,
                        before_snippet=b_snip,
                        after_snippet=a_snip,
                        affected='deploy config',
                        migration_note=f"Verify deployment behavior with updated '{k}' setting.",
                    ))
            else:
                findings.append(_make_finding(
                    rule_id='removed_config_setting',
                    severity='Risky',
                    category='database',
                    title=f"Removed config setting '{k}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=b_snip,
                    affected='deploy config',
                    migration_note=f"Ensure no modules or deployment checks still expect '{k}'.",
                    symbol=k,
                ))

    return findings


# ── Category D: Package & Contract Files ──────────────────────

def _parse_major_version(spec: str) -> int | None:
    """Extract major version integer from a version specifier string."""
    m = _SEMVER_MAJOR_RE.search(spec)
    return int(m.group(1)) if m else None


def _scan_package_json(diff_file: _DiffFile) -> list[dict]:
    """Detect changes to main/exports/bin and major dependency bumps in package.json."""
    findings: list[dict] = []
    b_entrypoints: dict[str, tuple[int, str]] = {}
    a_entrypoints: dict[str, tuple[int, str]] = {}
    b_deps: dict[str, tuple[int, int, str]] = {}
    a_deps: dict[str, tuple[int, int, str]] = {}

    skip_keys = {'version', 'name', 'description', 'license', 'author', 'private', 'type', 'main', 'exports', 'bin'}

    for hunk in diff_file.hunks:
        for op, old_ln, new_ln, text in hunk.entries:
            if op not in ('-', '+'):
                continue
            em = _PKG_ENTRYPOINT_RE.match(text)
            if em:
                ep = em.group(1)
                if op == '-':
                    b_entrypoints[ep] = (old_ln or 1, text)
                else:
                    a_entrypoints[ep] = (new_ln or 1, text)
                continue

            dm = _PKG_DEP_RE.match(text)
            if dm:
                pkg, ver = dm.group(1), dm.group(2)
                if pkg in skip_keys:
                    continue
                major = _parse_major_version(ver)
                if major is not None:
                    if op == '-':
                        b_deps[pkg] = (major, old_ln or 1, text)
                    else:
                        a_deps[pkg] = (major, new_ln or 1, text)

    for ep, (b_ln, b_snip) in b_entrypoints.items():
        if ep in a_entrypoints:
            a_ln, a_snip = a_entrypoints[ep]
            if b_snip.strip() != a_snip.strip():
                findings.append(_make_finding(
                    rule_id='package_entrypoint_changed',
                    severity='Breaking',
                    category='package',
                    title=f"Changed package.json '{ep}' entry point",
                    file_path=diff_file.file_path,
                    line=a_ln,
                    before_snippet=b_snip,
                    after_snippet=a_snip,
                    affected='package consumers',
                    migration_note=f"Verify downstream imports/scripts against updated '{ep}' path.",
                ))
        else:
            findings.append(_make_finding(
                rule_id='package_entrypoint_removed',
                severity='Breaking',
                category='package',
                title=f"Removed package.json '{ep}' entry point",
                file_path=diff_file.file_path,
                line=b_ln,
                before_snippet=b_snip,
                affected='package consumers',
                migration_note=f"Consumers relying on '{ep}' resolution may fail to resolve module.",
            ))

    for pkg, (b_maj, _, b_snip) in b_deps.items():
        if pkg in a_deps:
            a_maj, a_ln, a_snip = a_deps[pkg]
            if a_maj > b_maj:
                findings.append(_make_finding(
                    rule_id='major_dependency_bump',
                    severity='Risky',
                    category='package',
                    title=f"Major dependency bump for '{pkg}': v{b_maj} -> v{a_maj}",
                    file_path=diff_file.file_path,
                    line=a_ln,
                    before_snippet=b_snip,
                    after_snippet=a_snip,
                    affected='runtime dependencies',
                    migration_note=f"Review '{pkg}' v{a_maj} migration guide for breaking API changes.",
                ))

    return findings


def _scan_requirements_txt(diff_file: _DiffFile) -> list[dict]:
    """Detect major dependency bumps in requirements.txt."""
    findings: list[dict] = []
    b_reqs: dict[str, tuple[int, int, str]] = {}
    a_reqs: dict[str, tuple[int, int, str]] = {}

    for hunk in diff_file.hunks:
        for op, old_ln, new_ln, text in hunk.entries:
            if op not in ('-', '+'):
                continue
            rm = _REQ_TXT_RE.match(text)
            if not rm:
                continue
            pkg = rm.group(1).lower().replace('_', '-')
            major = _parse_major_version(rm.group(2))
            if major is None:
                continue
            if op == '-':
                b_reqs[pkg] = (major, old_ln or 1, text)
            else:
                a_reqs[pkg] = (major, new_ln or 1, text)

    for pkg, (b_maj, _, b_snip) in b_reqs.items():
        if pkg in a_reqs:
            a_maj, a_ln, a_snip = a_reqs[pkg]
            if a_maj > b_maj:
                findings.append(_make_finding(
                    rule_id='major_dependency_bump',
                    severity='Risky',
                    category='package',
                    title=f"Major dependency bump for '{pkg}': v{b_maj} -> v{a_maj}",
                    file_path=diff_file.file_path,
                    line=a_ln,
                    before_snippet=b_snip,
                    after_snippet=a_snip,
                    affected='runtime dependencies',
                    migration_note=f"Check '{pkg}' v{a_maj} release notes for breaking changes.",
                ))
    return findings


def _is_openapi_or_schema_file(diff_file: _DiffFile) -> bool:
    """Return True if diff content indicates an OpenAPI or JSON Schema document."""
    markers = ('openapi:', 'paths:', '"openapi"', '"paths"', '"properties"', 'properties:', '"$schema"')
    for hunk in diff_file.hunks:
        for _, _, _, text in hunk.entries:
            if any(m in text for m in markers):
                return True
    return False


def _extract_yaml_schema_facts(stream: list[tuple[str, int, str]]) -> dict[str, dict[str, tuple[int, str, bool]]]:
    """Extract paths, properties, enums, and required fields from a YAML hunk stream."""
    facts: dict[str, dict[str, tuple[int, str, bool]]] = {
        'paths': {},
        'methods': {},
        'properties': {},
        'enum': {},
        'required': {},
    }
    stack: list[tuple[int, str]] = []

    for op, line_no, text in stream:
        stripped = text.strip()
        if not stripped or stripped.startswith('#'):
            continue
        indent = len(text) - len(text.lstrip(' '))
        has_diff = op != ' '

        if stripped.startswith('- '):
            while stack and stack[-1][0] > indent:
                stack.pop()
            parent = stack[-1][1] if stack else ''
            val = stripped[2:].strip().strip('\'"')
            if parent == 'enum' and val:
                facts['enum'][val] = (line_no, text, has_diff)
            elif parent == 'required' and val:
                facts['required'][val] = (line_no, text, has_diff)
            continue

        kvm = _YAML_KV_RE.match(stripped)
        if not kvm:
            continue
        key = kvm.group(1).strip().strip('\'"')
        val = kvm.group(2).strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1] if stack else ''

        if parent == 'paths' or (key.startswith('/') and indent <= 4):
            facts['paths'][key] = (line_no, text, has_diff)
        elif parent.startswith('/') and key.lower() in _HTTP_METHODS:
            facts['methods'][f'{key.upper()} {parent}'] = (line_no, text, has_diff)
        elif parent == 'properties':
            facts['properties'][key] = (line_no, text, has_diff)
        elif key == 'enum' and val.startswith('[') and val.endswith(']'):
            for item in _split_top_level(val[1:-1], ','):
                clean = item.strip().strip('\'"')
                if clean:
                    facts['enum'][clean] = (line_no, text, has_diff)
        elif key == 'required' and val.startswith('[') and val.endswith(']'):
            for item in _split_top_level(val[1:-1], ','):
                clean = item.strip().strip('\'"')
                if clean:
                    facts['required'][clean] = (line_no, text, has_diff)

        stack.append((indent, key))

    return facts


def _extract_json_schema_facts(stream: list[tuple[str, int, str]]) -> dict[str, dict[str, tuple[int, str, bool]]]:
    """Extract paths, properties, enums, and required fields from a JSON hunk stream."""
    facts: dict[str, dict[str, tuple[int, str, bool]]] = {
        'paths': {},
        'methods': {},
        'properties': {},
        'enum': {},
        'required': {},
    }
    stack: list[tuple[int, str]] = []

    for op, line_no, text in stream:
        stripped = text.strip()
        if not stripped:
            continue
        indent = len(text) - len(text.lstrip(' '))
        has_diff = op != ' '

        kvm = _JSON_KV_RE.match(stripped)
        if kvm:
            key = kvm.group(1)
            val = kvm.group(2).rstrip(',').strip()
            while stack and stack[-1][0] >= indent:
                stack.pop()
            parent = stack[-1][1] if stack else ''

            if parent == 'paths' or (key.startswith('/') and indent <= 6):
                facts['paths'][key] = (line_no, text, has_diff)
            elif parent.startswith('/') and key.lower() in _HTTP_METHODS:
                facts['methods'][f'{key.upper()} {parent}'] = (line_no, text, has_diff)
            elif parent == 'properties':
                facts['properties'][key] = (line_no, text, has_diff)
            elif key == 'enum' and val.startswith('[') and ']' in val:
                inner = val[1:val.rfind(']')]
                for item in _split_top_level(inner, ','):
                    clean = item.strip().strip('"')
                    if clean:
                        facts['enum'][clean] = (line_no, text, has_diff)
            elif key == 'required' and val.startswith('[') and ']' in val:
                inner = val[1:val.rfind(']')]
                for item in _split_top_level(inner, ','):
                    clean = item.strip().strip('"')
                    if clean:
                        facts['required'][clean] = (line_no, text, has_diff)

            if val.startswith('{') or val.startswith('['):
                if not (val.startswith('[') and ']' in val) and not (val.startswith('{') and '}' in val):
                    stack.append((indent, key))
            continue

        if stripped.startswith('"'):
            while stack and stack[-1][0] >= indent:
                stack.pop()
            parent = stack[-1][1] if stack else ''
            item = stripped.rstrip(',').strip().strip('"')
            if parent == 'enum' and item:
                facts['enum'][item] = (line_no, text, has_diff)
            elif parent == 'required' and item:
                facts['required'][item] = (line_no, text, has_diff)
        elif stripped.startswith(('}', ']')):
            while stack and stack[-1][0] >= indent:
                stack.pop()

    return facts


def _scan_openapi_or_schema(diff_file: _DiffFile) -> list[dict]:
    """Detect breaking OpenAPI / JSON Schema changes."""
    ext = os.path.splitext(diff_file.file_path.lower())[1]
    is_json = ext in _JSON_EXTENSIONS
    findings: list[dict] = []

    for hunk in diff_file.hunks:
        b_stream = _stream_lines(hunk, '-')
        a_stream = _stream_lines(hunk, '+')
        b_facts = _extract_json_schema_facts(b_stream) if is_json else _extract_yaml_schema_facts(b_stream)
        a_facts = _extract_json_schema_facts(a_stream) if is_json else _extract_yaml_schema_facts(a_stream)

        for key, (ln, snip, is_diff) in b_facts['paths'].items():
            if is_diff and key not in a_facts['paths']:
                findings.append(_make_finding(
                    rule_id='openapi_removed_path',
                    severity='Breaking',
                    category='package',
                    title=f"Removed OpenAPI path '{key}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='API clients',
                    migration_note=f"Restore '{key}' or version the OpenAPI specification before removing it.",
                    symbol=key,
                ))

        for key, (ln, snip, is_diff) in b_facts['methods'].items():
            if is_diff and key not in a_facts['methods']:
                findings.append(_make_finding(
                    rule_id='openapi_removed_method',
                    severity='Breaking',
                    category='package',
                    title=f"Removed OpenAPI operation '{key}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='API clients',
                    migration_note=f"Keep operation '{key}' deprecated before removal.",
                ))

        for key, (ln, snip, is_diff) in b_facts['properties'].items():
            if is_diff and key not in a_facts['properties']:
                findings.append(_make_finding(
                    rule_id='schema_removed_property',
                    severity='Breaking',
                    category='package',
                    title=f"Removed schema property '{key}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='API clients',
                    migration_note=f"Clients parsing '{key}' from payloads will break if removed.",
                ))

        for key, (ln, snip, is_diff) in b_facts['enum'].items():
            if is_diff and key not in a_facts['enum']:
                findings.append(_make_finding(
                    rule_id='schema_removed_enum',
                    severity='Breaking',
                    category='package',
                    title=f"Removed schema enum value '{key}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    before_snippet=snip,
                    affected='API clients',
                    migration_note=f"Existing clients sending or expecting enum value '{key}' will fail validation.",
                ))

        for key, (ln, snip, is_diff) in a_facts['required'].items():
            if is_diff and key not in b_facts['required']:
                findings.append(_make_finding(
                    rule_id='schema_added_required',
                    severity='Breaking',
                    category='package',
                    title=f"Added required schema field '{key}'",
                    file_path=diff_file.file_path,
                    line=ln,
                    after_snippet=snip,
                    affected='API clients',
                    migration_note=f"Existing request payloads omitting '{key}' will now be rejected.",
                ))

    return findings


# ── Usage Cross-Check ─────────────────────────────────────────

def _rank_repo_files(
    target_files: list[str],
    repo_tree_entries: list[dict],
    diff_paths: set[str],
    max_repo_files: int,
) -> list[str]:
    """Select up to `max_repo_files` related source files from `repo_tree_entries`."""
    if max_repo_files <= 0 or not repo_tree_entries:
        return []

    target_dirs = {os.path.dirname(p).replace('\\', '/') for p in target_files}
    target_exts = {os.path.splitext(p.lower())[1] for p in target_files}
    scored: list[tuple[int, str]] = []

    for entry in repo_tree_entries:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get('type', 'blob')
        if entry_type and entry_type != 'blob':
            continue
        path = (entry.get('path') or '').strip()
        if not path or path in diff_paths or should_skip_file(path):
            continue
        ext = os.path.splitext(path.lower())[1]
        if ext not in _SOURCE_TREE_EXTENSIONS:
            continue
        size = entry.get('size', 0)
        if isinstance(size, int) and size > 250_000:
            continue

        score = 0
        norm_dir = os.path.dirname(path).replace('\\', '/')
        if norm_dir in target_dirs:
            score += 50
        elif any(norm_dir.startswith(d.split('/')[0]) for d in target_dirs if d):
            score += 20
        if ext in target_exts:
            score += 15
        base = os.path.basename(path.lower())
        if any(tok in base for tok in ('view', 'service', 'url', 'route', 'api', 'controller', 'main', 'app', 'index')):
            score += 10
        if 'test' in path.lower():
            score -= 5
        scored.append((score, path))

    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    return [path for _, path in scored[:max_repo_files]]


def _extract_file_text(fetched: object) -> str:
    """Normalize `fetch_file_fn` return value into a text string."""
    if isinstance(fetched, str):
        return fetched
    if isinstance(fetched, dict):
        return str(fetched.get('decoded_content') or fetched.get('content') or '')
    return ''


def _symbol_matches_text(symbol: str, text: str) -> bool:
    """Check if `symbol` is referenced in `text` (word-boundary for identifiers, substring for routes)."""
    if not symbol or not text:
        return False
    if symbol.startswith('/'):
        return symbol in text
    if len(symbol) < 2:
        return False
    return bool(re.search(rf'\b{re.escape(symbol)}\b', text))


def _cross_check_usage(
    findings: list[dict],
    parsed_files: list[_DiffFile],
    *,
    repo_tree_entries: list[dict] | None,
    fetch_file_fn,
    max_repo_files: int,
    start_time: float,
    time_budget_sec: float,
) -> tuple[int, bool]:
    """
    Search other PR diff files and up to `max_repo_files` repo files for remaining symbol references.

    Returns `(repo_files_checked, hit_time_budget)`.
    """
    symbol_findings = [f for f in findings if f.get('symbol')]
    if not symbol_findings:
        return 0, False

    # Build resulting text (context + added lines) per PR diff file
    pr_file_texts: dict[str, str] = {}
    for df in parsed_files:
        lines: list[str] = []
        for hunk in df.hunks:
            for op, _, _, txt in hunk.entries:
                if op in (' ', '+'):
                    lines.append(txt)
        if lines:
            pr_file_texts[df.file_path] = '\n'.join(lines)

    # Fetch up to max_repo_files related files once and cache their contents
    repo_cache: dict[str, str] = {}
    hit_budget = False
    if repo_tree_entries and fetch_file_fn is not None and max_repo_files > 0:
        target_files = [f['file'] for f in symbol_findings]
        diff_paths = {df.file_path for df in parsed_files}
        candidates = _rank_repo_files(target_files, repo_tree_entries, diff_paths, max_repo_files)
        for path in candidates:
            if time.monotonic() - start_time >= time_budget_sec:
                hit_budget = True
                break
            try:
                content = _extract_file_text(fetch_file_fn(path))
            except Exception:
                content = ''
            repo_cache[path] = content

    for finding in symbol_findings:
        if time.monotonic() - start_time >= time_budget_sec:
            hit_budget = True
            break
        sym = finding['symbol']
        origin = finding['file']
        refs: list[str] = []

        for other_path, text in pr_file_texts.items():
            if other_path != origin and _symbol_matches_text(sym, text):
                refs.append(other_path)

        for repo_path, text in repo_cache.items():
            if repo_path != origin and _symbol_matches_text(sym, text):
                if repo_path not in refs:
                    refs.append(repo_path)

        if refs:
            finding['stillReferenced'] = True
            finding['referencedIn'] = refs[:10]
            finding['severity'] = 'Breaking'
            base_affected = finding.get('affected') or 'internal callers'
            preview = ', '.join(refs[:3])
            suffix = f' (+{len(refs) - 3} more)' if len(refs) > 3 else ''
            if preview not in base_affected:
                finding['affected'] = f'{base_affected} ({preview}{suffix})'

    return len(repo_cache), hit_budget


# ── Markdown Report & Entrypoint ──────────────────────────────

def _build_markdown_report(
    *,
    verdict: str,
    breaking_count: int,
    risky_count: int,
    info_count: int,
    findings: list[dict],
    files_scanned: int,
    repo_files_checked: int,
    truncated: bool,
) -> str:
    """Render a concise masked markdown summary of breaking-change findings."""
    lines = [
        '## CodeSentinel Breaking Change Analysis',
        '',
        f'**Verdict:** {verdict}',
        (
            f'**Counts:** {breaking_count} Breaking | {risky_count} Risky | {info_count} Info '
            f'| **Files Scanned:** {files_scanned} | **Repo Files Checked:** {repo_files_checked}'
        ),
    ]
    if truncated:
        lines.extend(['', '> Analysis output was truncated due to time, file, or finding limits.'])

    if not findings:
        lines.extend(['', 'No breaking or risky contract changes detected in this diff.'])
        return '\n'.join(lines)

    lines.extend(['', '### Findings', ''])
    for item in findings:
        ref_note = ''
        if item.get('stillReferenced') and item.get('referencedIn'):
            ref_note = f" — still referenced in `{', '.join(item['referencedIn'][:3])}`"
        lines.append(
            f"- **[{item['severity']}]** `{item['title']}` in "
            f"`{item['file']}:{item['line']}` ({item['affected']}){ref_note}"
        )
    return '\n'.join(lines)


def analyze_pr_breaking_changes(
    diff_text: str,
    *,
    repo_tree_entries: list[dict] | None = None,
    fetch_file_fn=None,
    max_repo_files: int = 10,
    time_budget_sec: float = 2.0,
    max_files: int = 50,
    max_findings: int = 100,
) -> dict:
    """
    Analyze a unified PR diff for breaking changes across 4 rule categories and usage cross-checks.

    Categories:
      1. Python & JS/TS symbols and function signatures / return keys
      2. HTTP API routes, methods, and serializer/response schemas
      3. Database models, migrations, SQL statements, and env/config keys
      4. Package manifests (`package.json`, `requirements.txt`) and OpenAPI/JSON Schema contracts
    """
    start_time = time.monotonic()
    parsed_files = _parse_unified_diff(diff_text)

    findings: list[dict] = []
    seen_keys: set[tuple[str, int, str, str]] = set()
    files_scanned = 0
    files_skipped = 0
    truncated = False

    for parsed in parsed_files:
        if parsed.is_binary or should_skip_file(parsed.file_path):
            files_skipped += 1
            continue

        if files_scanned >= max_files or len(findings) >= max_findings:
            truncated = True
            break

        if time.monotonic() - start_time >= time_budget_sec:
            truncated = True
            break

        files_scanned += 1
        file_findings: list[dict] = []
        path_lower = parsed.file_path.lower()
        base = os.path.basename(path_lower)
        ext = os.path.splitext(path_lower)[1]

        if ext in _CODE_EXTENSIONS:
            file_findings.extend(_scan_code_symbols_and_signatures(parsed))
            file_findings.extend(_scan_http_apis(parsed))

        file_findings.extend(_scan_database_and_config(parsed))

        if base == 'package.json':
            file_findings.extend(_scan_package_json(parsed))
        elif 'requirements' in base and ext == '.txt':
            file_findings.extend(_scan_requirements_txt(parsed))
        elif (ext in _YAML_EXTENSIONS or ext in _JSON_EXTENSIONS) and _is_openapi_or_schema_file(parsed):
            file_findings.extend(_scan_openapi_or_schema(parsed))

        for item in file_findings:
            if len(findings) >= max_findings:
                truncated = True
                break
            dedup_key = (item['file'], item['line'], item['ruleId'], item['title'])
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                findings.append(item)

        if len(findings) >= max_findings:
            truncated = True
            break

    repo_files_checked = 0
    if time.monotonic() - start_time < time_budget_sec:
        repo_files_checked, hit_budget = _cross_check_usage(
            findings,
            parsed_files,
            repo_tree_entries=repo_tree_entries,
            fetch_file_fn=fetch_file_fn,
            max_repo_files=max_repo_files,
            start_time=start_time,
            time_budget_sec=time_budget_sec,
        )
        if hit_budget:
            truncated = True

    findings.sort(key=lambda f: (_SEVERITY_ORDER.get(f['severity'], 9), f['file'], f['line']))

    breaking_count = sum(1 for f in findings if f['severity'] == 'Breaking')
    risky_count = sum(1 for f in findings if f['severity'] == 'Risky')
    info_count = sum(1 for f in findings if f['severity'] == 'Info')

    if breaking_count > 0:
        verdict = 'Likely breaking'
    elif risky_count > 0:
        verdict = 'Review'
    else:
        verdict = 'No breaking changes'

    scan_time_ms = round((time.monotonic() - start_time) * 1000.0, 2)
    markdown_report = _build_markdown_report(
        verdict=verdict,
        breaking_count=breaking_count,
        risky_count=risky_count,
        info_count=info_count,
        findings=findings,
        files_scanned=files_scanned,
        repo_files_checked=repo_files_checked,
        truncated=truncated,
    )

    return {
        'verdict': verdict,
        'breakingCount': breaking_count,
        'riskyCount': risky_count,
        'infoCount': info_count,
        'findings': findings,
        'repoFilesChecked': repo_files_checked,
        'filesScanned': files_scanned,
        'filesSkipped': files_skipped,
        'truncated': truncated,
        'scanTimeMs': scan_time_ms,
        'markdownReport': markdown_report,
    }
