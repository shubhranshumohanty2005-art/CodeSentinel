# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Pure-Python PR coverage gap analyzer engine.

Note on parsing strategy:
    Python and JS/TS function/method extraction uses heuristic regular expressions
    combined with indentation tracking (Python) and brace/parenthesis depth tracking
    (JS/TS) over unified diff hunks — it is NOT a full AST parser. This keeps
    analysis dependency-free and fast within strict per-PR time budgets.
"""
from dataclasses import dataclass, field
import logging
import os
import re
import time
from typing import Callable

from apps.ai.diff_utils import should_skip_file
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)

_HUNK_HEADER_RE = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@(.*)$')

_PY_CLASS_RE = re.compile(r'^([ \t]*)class\s+([A-Za-z_][A-Za-z0-9_]*)\b')
_PY_DEF_RE = re.compile(r'^([ \t]*)(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(')

_JS_CLASS_RE = re.compile(
    r'^([ \t]*)(export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)\b'
)
_JS_FUNCTION_RE = re.compile(
    r'^([ \t]*)(export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*'
    r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>{;\n]*>)?\s*\('
)
_JS_EXPORT_DEFAULT_ANON_RE = re.compile(
    r'^([ \t]*)export\s+default\s+(?:async\s+)?function\s*\('
)
_JS_VAR_ASSIGN_RE = re.compile(
    r'^([ \t]*)(export\s+(?:default\s+)?)?(?:const|let|var)\s+'
    r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]{1,120})?=\s*(?:async[ \t]+)?'
)
_JS_ARROW_IDENT_RE = re.compile(r'^[A-Za-z_$][A-Za-z0-9_$]*\s*=>')
_JS_CLASS_METHOD_RE = re.compile(
    r'^([ \t]*)(?:(?:public|private|protected|static|readonly|override|async|get|set)[ \t]+){0,6}'
    r'\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>{;\n]*>)?\s*\([^()\n]*\)\s*(?::\s*[^{\n;]+)?\{'
)
_JS_CLASS_ARROW_PROP_RE = re.compile(
    r'^([ \t]*)(?:(?:public|private|protected|static|readonly|override)[ \t]+){0,5}'
    r'([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]{1,80})?=\s*(?:async[ \t]+)?'
)
_JS_PRIVATE_MOD_RE = re.compile(r'^\s*private\s+')

_JS_CONTROL_KEYWORDS = frozenset({
    'if', 'else', 'for', 'while', 'switch', 'case', 'catch', 'finally', 'try',
    'do', 'with', 'return', 'throw', 'typeof', 'delete', 'void', 'await',
    'yield', 'new', 'super', 'this', 'import', 'export', 'from', 'as',
    'default', 'class', 'extends', 'implements', 'interface', 'type', 'enum',
})

_JS_TEST_EXT_RE = re.compile(r'\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$', re.IGNORECASE)

_BRANCH_TOKEN_RE = re.compile(r'\b(?:if|elif|else|switch|case|for|while)\b|\?[^?:\n]+:')
_IO_TOKEN_RE = re.compile(
    r'(?:\bopen\s*\(|\brequests\.|\bfetch\s*\(|\baxios\b|\bdb\.|\bfirestore\b|\bredis\b|'
    r'\bsubprocess\b|\breadFile(?:Sync)?\b|\bwriteFile(?:Sync)?\b|\bfs\.|\bhttpx\.|'
    r'\burllib\.|\baiohttp\b|\bsocket\.|\.(?:execute|query|collection|document)\s*\(|'
    r'\b(?:SELECT|INSERT|UPDATE|DELETE)\b)'
)
_ERROR_TOKEN_RE = re.compile(r'\b(?:try|except|catch|raise|throw)\b')

_SKIP_DIR_SEGMENTS = (
    '/node_modules/',
    '/dist/',
    '/build/',
    '/vendor/',
    '/migrations/',
)

_SKIP_SUFFIXES = (
    '.d.ts',
    '.d.mts',
    '.d.cts',
    '.min.js',
    '.min.css',
    '.config.js',
    '.config.ts',
    '.config.mjs',
    '.config.cjs',
)

_SKIP_CONFIG_PREFIXES = (
    'vite.config.',
    'tailwind.config.',
    'postcss.config.',
    'eslint.config.',
)

_PY_EXTENSIONS = ('.py',)
_JSTS_EXTENSIONS = ('.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs')
_CODE_EXTENSIONS = _PY_EXTENSIONS + _JSTS_EXTENSIONS
_IDENTIFIER_RE = re.compile(r'[A-Za-z_$][A-Za-z0-9_$]*')
_MAX_TEST_FILE_CHARS = 500_000


@dataclass
class _ParsedHunk:
    """Single unified diff hunk with starting line number and optional header context."""

    new_start: int
    header_context: str
    lines: list[tuple[int, str, bool]] = field(default_factory=list)


@dataclass
class _ParsedDiffFile:
    """Container for a single file's parsed unified diff hunks."""

    file_path: str
    hunks: list[_ParsedHunk] = field(default_factory=list)
    is_binary: bool = False
    is_deleted: bool = False


@dataclass
class _ExtractedFunc:
    """Intermediate representation of an added or modified function/method."""

    name: str
    qualified_name: str
    file: str
    line: int
    language: str
    is_public: bool
    sig_line: str
    body_lines: list[str] = field(default_factory=list)
    has_added_lines: bool = False
    is_hunk_seeded: bool = False


@dataclass
class _PyScope:
    """Active Python class or function scope tracked by indentation."""

    kind: str  # 'class' | 'function'
    name: str
    indent: int | None
    func: _ExtractedFunc | None = None
    seen_body_indent: int | None = None
    in_multiline_sig: bool = False
    sig_paren_depth: int = 0


@dataclass
class _JsScope:
    """Active JS/TS class or function scope tracked by brace/paren depth."""

    kind: str  # 'class' | 'function'
    name: str
    target_depth: int
    is_exported: bool = False
    func: _ExtractedFunc | None = None
    awaiting_brace: bool = False
    paren_mode: bool = False
    target_paren_depth: int = 0
    single_line: bool = False


def _normalize_path(path: str) -> str:
    """Normalize slashes and strip leading relative prefixes."""
    if not path:
        return ''
    norm = path.replace('\\', '/').strip()
    while norm.startswith('./'):
        norm = norm[2:]
    return norm.lstrip('/')


def detect_language(path: str) -> str | None:
    """Return ``'python'``, ``'js_ts'``, or ``None`` for unsupported file types."""
    lower = _normalize_path(path).lower()
    if lower.endswith(_PY_EXTENSIONS):
        return 'python'
    if lower.endswith(_JSTS_EXTENSIONS):
        return 'js_ts'
    return None


def is_test_file(path: str) -> bool:
    """
    Return True if ``path`` matches common Python or JS/TS test file conventions.

    Matches ``test_*.py``, ``*_test.py``, ``tests.py``, ``/tests/``, ``/test/``,
    ``*.test.{js,jsx,ts,tsx,mjs,cjs}``, ``*.spec.{js,jsx,ts,tsx,mjs,cjs}``,
    and ``/__tests__/``, while excluding vendored/generated directories.
    """
    norm = _normalize_path(path)
    if not norm:
        return False

    lower = norm.lower()
    if detect_language(lower) is None:
        return False

    padded = f'/{lower}'
    if any(seg in padded for seg in ('/node_modules/', '/dist/', '/build/', '/vendor/')):
        return False
    if lower.endswith(('.min.js', '.d.ts', '.d.mts', '.d.cts', '.map')):
        return False

    base = lower.rsplit('/', 1)[-1]
    if base.startswith('test_') and base.endswith('.py'):
        return True
    if base.endswith('_test.py') or base == 'tests.py':
        return True
    if _JS_TEST_EXT_RE.search(base):
        return True
    if '/tests/' in padded or '/test/' in padded or '/__tests__/' in padded:
        return True
    return False


def should_skip_source_file(path: str) -> bool:
    """
    Return True if ``path`` should be skipped during source function extraction.

    Skips generated, vendored, config, migration, type-definition, lockfile,
    binary, unsupported, and test files.
    """
    if not path or should_skip_file(path):
        return True

    norm = _normalize_path(path)
    if not norm:
        return True

    lower = norm.lower()
    padded = f'/{lower}'
    if any(seg in padded for seg in _SKIP_DIR_SEGMENTS):
        return True
    if lower.endswith(_SKIP_SUFFIXES):
        return True

    base = lower.rsplit('/', 1)[-1]
    if base.startswith(_SKIP_CONFIG_PREFIXES):
        return True
    if base in ('package-lock.json', 'poetry.lock'):
        return True

    if is_test_file(norm):
        return True
    if detect_language(norm) is None:
        return True
    return False


def _extract_git_path(raw_header: str) -> str:
    """Extract the target ``b/...`` path from a ``diff --git`` header line."""
    # Handle quoted paths: diff --git "a/foo bar.py" "b/foo bar.py"
    if '" b/' in raw_header or '" "b/' in raw_header:
        idx = raw_header.rfind('"b/')
        if idx != -1:
            return raw_header[idx + 3:].rstrip('"').strip()
    parts = raw_header.split(' b/', 1)
    if len(parts) > 1:
        return parts[1].strip().strip('"')
    return 'unknown'


def _parse_unified_diff(
    diff_text: str,
    *,
    start_time: float,
    time_budget_sec: float,
) -> tuple[list[_ParsedDiffFile], bool]:
    """Parse a unified diff into per-file hunks while respecting the time budget."""
    if not diff_text or not diff_text.strip():
        return [], False

    parsed_files: list[_ParsedDiffFile] = []
    current: _ParsedDiffFile | None = None
    current_hunk: _ParsedHunk | None = None
    new_line_no = 0
    timed_out = False

    for idx, raw_line in enumerate(diff_text.splitlines()):
        if idx % 250 == 0 and (time.monotonic() - start_time >= time_budget_sec):
            timed_out = True
            break

        if raw_line.startswith('diff --git '):
            current = _ParsedDiffFile(file_path=_extract_git_path(raw_line))
            parsed_files.append(current)
            current_hunk = None
            new_line_no = 0
            continue

        if raw_line.startswith('Binary files ') and ' differ' in raw_line:
            if current is not None:
                current.is_binary = True
            continue

        if raw_line.startswith('+++ '):
            target = raw_line[4:].strip().strip('"')
            if target == '/dev/null':
                if current is not None:
                    current.is_deleted = True
            else:
                clean_path = target[2:] if target.startswith('b/') else target
                if current is None:
                    current = _ParsedDiffFile(file_path=clean_path)
                    parsed_files.append(current)
                else:
                    current.file_path = clean_path
            current_hunk = None
            continue

        if (
            raw_line.startswith('--- ')
            or raw_line.startswith('index ')
            or raw_line.startswith('new file mode')
            or raw_line.startswith('deleted file mode')
            or raw_line.startswith('rename ')
            or raw_line.startswith('similarity index')
        ):
            continue

        hunk_match = _HUNK_HEADER_RE.match(raw_line)
        if hunk_match:
            if current is None:
                current = _ParsedDiffFile(file_path='unknown')
                parsed_files.append(current)
            new_line_no = int(hunk_match.group(1))
            header_ctx = hunk_match.group(3).strip()
            current_hunk = _ParsedHunk(new_start=new_line_no, header_context=header_ctx)
            current.hunks.append(current_hunk)
            continue

        if current is None or current_hunk is None:
            continue

        if raw_line.startswith('+'):
            current_hunk.lines.append((new_line_no, raw_line[1:], True))
            new_line_no += 1
        elif raw_line.startswith('-') or raw_line.startswith('\\ No newline'):
            continue
        else:
            content = raw_line[1:] if raw_line.startswith(' ') else raw_line
            current_hunk.lines.append((new_line_no, content, False))
            new_line_no += 1

    return parsed_files, timed_out


def _strip_py_comment(line: str) -> str:
    """Return ``line`` with any trailing ``# ...`` comment outside string literals removed."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == '\\':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch == '#':
            return line[:idx].rstrip()
        if ch in ('"', "'"):
            in_quote = ch
    return line.rstrip()


def _count_py_parens(line: str) -> int:
    """Count net parentheses balance on a Python line, ignoring comments and quotes."""
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == '\\':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch == '#':
            break
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
    return depth


def _register_or_merge_func(
    funcs: list[_ExtractedFunc],
    by_qname: dict[str, _ExtractedFunc],
    new_func: _ExtractedFunc,
) -> _ExtractedFunc:
    """Register a new extracted function or merge into an existing hunk-seeded entry."""
    existing = by_qname.get(new_func.qualified_name)
    if existing is not None:
        if existing.is_hunk_seeded and not new_func.is_hunk_seeded:
            existing.line = new_func.line
            existing.sig_line = new_func.sig_line
            existing.is_hunk_seeded = False
            if new_func.has_added_lines:
                existing.has_added_lines = True
            return existing
        if new_func.is_hunk_seeded:
            return existing
    funcs.append(new_func)
    if new_func.qualified_name not in by_qname or new_func.is_hunk_seeded is False:
        by_qname[new_func.qualified_name] = new_func
    return new_func


def _extract_python_functions(
    file_path: str,
    hunks: list[_ParsedHunk],
    *,
    start_time: float,
    time_budget_sec: float,
) -> tuple[list[_ExtractedFunc], bool]:
    """Extract added or modified Python functions/methods using indentation tracking."""
    funcs: list[_ExtractedFunc] = []
    by_qname: dict[str, _ExtractedFunc] = {}
    timed_out = False

    for hunk in hunks:
        if time.monotonic() - start_time >= time_budget_sec:
            timed_out = True
            break

        stack: list[_PyScope] = []
        ctx = hunk.header_context
        if ctx:
            cls_m = _PY_CLASS_RE.match(ctx)
            def_m = _PY_DEF_RE.match(ctx)
            if cls_m:
                stack.append(_PyScope(kind='class', name=cls_m.group(2), indent=None))
            elif def_m:
                fname = def_m.group(2)
                seeded_func = _ExtractedFunc(
                    name=fname,
                    qualified_name=fname,
                    file=file_path,
                    line=hunk.new_start,
                    language='python',
                    is_public=not fname.startswith('_'),
                    sig_line=ctx.strip(),
                    is_hunk_seeded=True,
                )
                seeded_func = _register_or_merge_func(funcs, by_qname, seeded_func)
                stack.append(_PyScope(kind='function', name=fname, indent=None, func=seeded_func))

        for idx, (line_no, text, is_added) in enumerate(hunk.lines):
            if idx % 100 == 0 and (time.monotonic() - start_time >= time_budget_sec):
                timed_out = True
                break

            stripped = text.strip()
            if not stripped or stripped.startswith('#'):
                continue

            expanded = text.expandtabs(4)
            indent = len(expanded) - len(expanded.lstrip(' '))

            # Handle multi-line signature continuation before popping scopes
            if stack and stack[-1].in_multiline_sig:
                active_sig = stack[-1]
                active_sig.sig_paren_depth += _count_py_parens(text)
                if active_sig.sig_paren_depth <= 0 and _strip_py_comment(stripped).endswith(':'):
                    active_sig.in_multiline_sig = False
                if active_sig.func is not None:
                    active_sig.func.body_lines.append(text)
                    if is_added:
                        active_sig.func.has_added_lines = True
                continue

            is_closing_bracket = stripped.startswith((')', ']', '}'))
            cls_match = _PY_CLASS_RE.match(text)
            def_match = _PY_DEF_RE.match(text)

            # Pop closed scopes based on indentation
            while stack and not is_closing_bracket:
                top = stack[-1]
                if top.indent is None:
                    if cls_match or def_match:
                        if top.seen_body_indent is None or indent < top.seen_body_indent:
                            stack.pop()
                            continue
                    elif top.seen_body_indent is not None and indent < top.seen_body_indent:
                        stack.pop()
                        continue
                    break
                if indent <= top.indent:
                    stack.pop()
                else:
                    break

            if cls_match:
                stack.append(_PyScope(kind='class', name=cls_match.group(2), indent=indent))
                continue

            if def_match:
                enclosing_func = next(
                    (s.func for s in reversed(stack) if s.kind == 'function' and s.func is not None),
                    None,
                )
                if enclosing_func is not None:
                    # Nested helper inside a function: attribute body to enclosing function
                    enclosing_func.body_lines.append(text)
                    if is_added:
                        enclosing_func.has_added_lines = True
                    continue

                fname = def_match.group(2)
                class_scope = next((s for s in reversed(stack) if s.kind == 'class'), None)
                qname = f'{class_scope.name}.{fname}' if class_scope else fname
                paren_bal = _count_py_parens(text)
                code_only = _strip_py_comment(stripped)
                in_multi = paren_bal > 0 or not code_only.endswith(':')
                func_obj = _ExtractedFunc(
                    name=fname,
                    qualified_name=qname,
                    file=file_path,
                    line=line_no,
                    language='python',
                    is_public=not fname.startswith('_'),
                    sig_line=stripped,
                    has_added_lines=is_added,
                    is_hunk_seeded=False,
                )
                func_obj = _register_or_merge_func(funcs, by_qname, func_obj)
                stack.append(
                    _PyScope(
                        kind='function',
                        name=fname,
                        indent=indent,
                        func=func_obj,
                        in_multiline_sig=in_multi,
                        sig_paren_depth=paren_bal,
                    )
                )
                continue

            # Regular body line
            for scope in stack:
                if scope.indent is None:
                    if scope.seen_body_indent is None or indent < scope.seen_body_indent:
                        scope.seen_body_indent = indent

            active_func = next(
                (s.func for s in reversed(stack) if s.kind == 'function' and s.func is not None),
                None,
            )
            if active_func is not None:
                active_func.body_lines.append(text)
                if is_added:
                    active_func.has_added_lines = True

        if timed_out:
            break

    return [f for f in funcs if f.has_added_lines], timed_out


def _scan_js_delimiters(line: str, in_block_comment: bool) -> tuple[int, int, bool, bool]:
    """
    Scan a JS/TS line outside strings and comments for brace/paren deltas.

    Returns ``(brace_delta, paren_delta, saw_open_brace, new_in_block_comment)``.
    """
    brace_delta = 0
    paren_delta = 0
    saw_open_brace = False
    in_quote: str | None = None
    escaped = False
    i = 0
    n = len(line)

    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ''

        if in_block_comment:
            if ch == '*' and nxt == '/':
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_quote:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue

        if ch == '/' and nxt == '/':
            break
        if ch == '/' and nxt == '*':
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", '`'):
            in_quote = ch
            i += 1
            continue

        if ch == '{':
            brace_delta += 1
            saw_open_brace = True
        elif ch == '}':
            brace_delta -= 1
        elif ch == '(':
            paren_delta += 1
        elif ch == ')':
            paren_delta -= 1
        i += 1

    return brace_delta, paren_delta, saw_open_brace, in_block_comment


def _rhs_is_arrow_or_func(rhs: str) -> bool:
    """Check if the RHS of a JS/TS assignment is an arrow function or function expression."""
    trimmed = rhs.strip()
    if not trimmed:
        return False
    if trimmed.startswith('function') and (len(trimmed) == 8 or trimmed[8] in ' (*'):
        return True
    if trimmed.startswith('('):
        # Find matching ')' while respecting nested parens (e.g., TS callback types)
        depth = 0
        for idx, ch in enumerate(trimmed):
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    after = trimmed[idx + 1:].lstrip()
                    # Optional return type annotation before =>
                    if '=>' in after:
                        return True
                    return False
        # Multi-line parameter list starting with '('
        return '=>' in trimmed
    return bool(_JS_ARROW_IDENT_RE.match(trimmed))


def _match_jsts_declaration(
    line: str,
    *,
    in_class: bool,
    at_hunk_root: bool,
) -> tuple[str, str, bool, bool] | None:
    """
    Match a JS/TS class, function, arrow function, or class method declaration.

    Returns ``(kind, name, is_exported, is_private)`` or ``None``.
    """
    cls_m = _JS_CLASS_RE.match(line)
    if cls_m:
        return ('class', cls_m.group(3), bool(cls_m.group(2)), False)

    fn_m = _JS_FUNCTION_RE.match(line)
    if fn_m:
        name = fn_m.group(3)
        return ('function', name, bool(fn_m.group(2)), False)

    if _JS_EXPORT_DEFAULT_ANON_RE.match(line):
        return ('function', 'default', True, False)

    var_m = _JS_VAR_ASSIGN_RE.match(line)
    if var_m:
        rhs = line[var_m.end():]
        if _rhs_is_arrow_or_func(rhs):
            name = var_m.group(3)
            return ('function', name, bool(var_m.group(2)), False)

    if in_class or at_hunk_root:
        method_m = _JS_CLASS_METHOD_RE.match(line)
        if method_m:
            name = method_m.group(2)
            if name not in _JS_CONTROL_KEYWORDS:
                is_priv = bool(_JS_PRIVATE_MOD_RE.match(line))
                return ('function', name, False, is_priv)

    if in_class:
        arrow_prop_m = _JS_CLASS_ARROW_PROP_RE.match(line)
        if arrow_prop_m:
            rhs = line[arrow_prop_m.end():]
            if _rhs_is_arrow_or_func(rhs):
                name = arrow_prop_m.group(2)
                if name not in _JS_CONTROL_KEYWORDS:
                    is_priv = bool(_JS_PRIVATE_MOD_RE.match(line))
                    return ('function', name, False, is_priv)

    return None


def _extract_jsts_functions(
    file_path: str,
    hunks: list[_ParsedHunk],
    *,
    start_time: float,
    time_budget_sec: float,
) -> tuple[list[_ExtractedFunc], bool]:
    """Extract added or modified JS/TS functions, components, hooks, and methods."""
    funcs: list[_ExtractedFunc] = []
    by_qname: dict[str, _ExtractedFunc] = {}
    timed_out = False

    for hunk in hunks:
        if time.monotonic() - start_time >= time_budget_sec:
            timed_out = True
            break

        stack: list[_JsScope] = []
        brace_depth = 0
        paren_depth = 0
        in_block_comment = False

        ctx = hunk.header_context
        if ctx:
            ctx_match = _match_jsts_declaration(ctx, in_class=False, at_hunk_root=True)
            if ctx_match:
                ckind, cname, cexp, cpriv = ctx_match
                if ckind == 'class':
                    stack.append(_JsScope(kind='class', name=cname, target_depth=-1, is_exported=cexp))
                else:
                    is_pub = False if cpriv else (cexp or not cname.startswith('_'))
                    seeded = _ExtractedFunc(
                        name=cname,
                        qualified_name=cname,
                        file=file_path,
                        line=hunk.new_start,
                        language='js_ts',
                        is_public=is_pub,
                        sig_line=ctx.strip(),
                        is_hunk_seeded=True,
                    )
                    seeded = _register_or_merge_func(funcs, by_qname, seeded)
                    stack.append(_JsScope(kind='function', name=cname, target_depth=-1, is_exported=cexp, func=seeded))

        for idx, (line_no, text, is_added) in enumerate(hunk.lines):
            if idx % 100 == 0 and (time.monotonic() - start_time >= time_budget_sec):
                timed_out = True
                break

            b_delta, p_delta, saw_open_brace, in_block_comment = _scan_js_delimiters(text, in_block_comment)
            stripped = text.strip()

            # Resolve pending multi-line signature brace
            for scope in stack:
                if scope.awaiting_brace and saw_open_brace:
                    scope.awaiting_brace = False
                    scope.target_depth = brace_depth

            active_func = next(
                (s.func for s in reversed(stack) if s.kind == 'function' and s.func is not None),
                None,
            )

            if active_func is not None:
                active_func.body_lines.append(text)
                if is_added:
                    active_func.has_added_lines = True
            elif stripped:
                in_class = any(s.kind == 'class' for s in stack)
                at_root = len(stack) == 0
                decl = _match_jsts_declaration(text, in_class=in_class, at_hunk_root=at_root)
                if decl is not None:
                    kind, name, is_exported, is_priv = decl
                    if kind == 'class':
                        stack.append(
                            _JsScope(
                                kind='class',
                                name=name,
                                target_depth=brace_depth,
                                is_exported=is_exported,
                                awaiting_brace=not saw_open_brace,
                            )
                        )
                    else:
                        class_scope = next((s for s in reversed(stack) if s.kind == 'class'), None)
                        qname = f'{class_scope.name}.{name}' if class_scope else name
                        class_exported = class_scope.is_exported if class_scope else False
                        is_public = False if is_priv else (is_exported or class_exported or not name.startswith('_'))
                        func_obj = _ExtractedFunc(
                            name=name,
                            qualified_name=qname,
                            file=file_path,
                            line=line_no,
                            language='js_ts',
                            is_public=is_public,
                            sig_line=stripped,
                            has_added_lines=is_added,
                            is_hunk_seeded=False,
                        )
                        func_obj = _register_or_merge_func(funcs, by_qname, func_obj)

                        # Determine how this function scope terminates
                        after_arrow = stripped.split('=>', 1)[1].lstrip() if '=>' in stripped else ''
                        is_paren_jsx = (not saw_open_brace) and after_arrow.startswith('(')
                        is_single_line = (
                            (not saw_open_brace)
                            and (not is_paren_jsx)
                            and ('=>' in stripped)
                        )
                        awaiting = (not saw_open_brace) and (not is_paren_jsx) and (not is_single_line)

                        stack.append(
                            _JsScope(
                                kind='function',
                                name=name,
                                target_depth=brace_depth,
                                is_exported=is_exported,
                                func=func_obj,
                                awaiting_brace=awaiting,
                                paren_mode=is_paren_jsx,
                                target_paren_depth=paren_depth,
                                single_line=is_single_line,
                            )
                        )

            brace_depth += b_delta
            paren_depth += p_delta

            # Pop finished scopes
            while stack:
                top = stack[-1]
                if top.single_line:
                    stack.pop()
                    continue
                if top.paren_mode:
                    if paren_depth <= top.target_paren_depth:
                        stack.pop()
                        continue
                    break
                if not top.awaiting_brace and brace_depth <= top.target_depth:
                    stack.pop()
                    continue
                break

        if timed_out:
            break

    return [f for f in funcs if f.has_added_lines], timed_out


def _compute_risk_hints(func: _ExtractedFunc) -> tuple[list[str], str]:
    """Compute heuristic risk hints and a concise summary string for a function."""
    hints: list[str] = []
    if func.is_public:
        hints.append('Public / exported')

    body_text = '\n'.join(func.body_lines)
    branch_hits = len(_BRANCH_TOKEN_RE.findall(body_text))
    if branch_hits >= 2:
        hints.append('Many branches')
    if _IO_TOKEN_RE.search(body_text):
        hints.append('Touches I/O')
    if _ERROR_TOKEN_RE.search(body_text):
        hints.append('Handles errors')

    risk_hint = ', '.join(hints) if hints else 'Low complexity helper'
    return hints, risk_hint


def _build_redacted_snippet(func: _ExtractedFunc) -> str:
    """Build a short snippet for a function with every line redacted via ``redact_line_secrets``."""
    lines: list[str] = []
    if func.sig_line:
        lines.append(redact_line_secrets(func.sig_line))
    for raw_line in func.body_lines:
        stripped = raw_line.strip()
        if not stripped or stripped == func.sig_line:
            continue
        lines.append(redact_line_secrets(stripped))
        if len(lines) >= 3:
            break
    joined = ' | '.join(lines) if lines else redact_line_secrets(func.name)
    if len(joined) > 240:
        return f'{joined[:237]}...'
    return joined


def _stem_without_test_affixes(path: str) -> tuple[str, str, str]:
    """Return ``(dir_path, stem, lower_base)`` for path matching."""
    norm = _normalize_path(path).lower()
    if '/' in norm:
        parent, base = norm.rsplit('/', 1)
    else:
        parent, base = '', norm
    stem = os.path.splitext(base)[0]
    return parent, stem, base


def _score_test_match(test_path: str, source_path: str) -> int:
    """
    Score how strongly ``test_path`` corresponds to ``source_path`` by naming conventions.

    Returns 0 if no module-level naming match is found.
    """
    src_parent, src_stem, _ = _stem_without_test_affixes(source_path)
    test_parent, test_stem, test_base = _stem_without_test_affixes(test_path)
    src_lang = detect_language(source_path)
    test_lang = detect_language(test_path)

    if not src_stem or not test_stem or src_lang != test_lang:
        return 0

    # Derive effective module stem when filename is generic (e.g. Button/index.jsx -> button)
    effective_stem = src_stem
    if src_stem in ('index', '__init__') and src_parent:
        effective_stem = src_parent.rsplit('/', 1)[-1]

    same_package = bool(
        src_parent
        and (
            test_parent == src_parent
            or test_parent == f'{src_parent}/tests'
            or test_parent == f'{src_parent}/test'
            or test_parent == f'{src_parent}/__tests__'
        )
    )

    if src_lang == 'python':
        exact_names = {f'test_{effective_stem}.py', f'{effective_stem}_test.py'}
        if test_base in exact_names:
            return 100 if same_package else 80
        if same_package and test_base == 'tests.py':
            return 70
        if len(effective_stem) >= 2 and re.search(
            rf'(?:^|_){re.escape(effective_stem)}(?:_|$)',
            test_stem,
        ):
            return 75 if same_package else 55
        return 0

    # JS / TS conventions
    test_core_stem = re.sub(r'\.(?:test|spec)$', '', test_stem)
    if test_core_stem == effective_stem:
        return 100 if same_package else 80
    if len(effective_stem) >= 2 and re.search(
        rf'(?:^|[._-]){re.escape(effective_stem)}(?:$|[._-])',
        test_core_stem,
    ):
        return 75 if same_package else 55
    return 0


def _collect_repo_test_paths(repo_tree_entries: list[dict] | None) -> list[str]:
    """Extract normalized test file paths from GitHub tree entries."""
    if not repo_tree_entries:
        return []
    seen: set[str] = set()
    test_paths: list[str] = []
    for entry in repo_tree_entries:
        if isinstance(entry, dict):
            if entry.get('type') == 'tree':
                continue
            raw_path = entry.get('path', '')
        else:
            raw_path = str(entry)
        norm = _normalize_path(raw_path)
        if norm and norm not in seen and is_test_file(norm):
            seen.add(norm)
            test_paths.append(norm)
    return test_paths


def _compute_gap_score_and_verdict(function_results: list[dict]) -> tuple[int, str]:
    """Compute weighted coverage gap score (0-100) and coverage verdict."""
    if not function_results:
        return 0, 'Well Covered'

    penalty_map = {
        'Covered': 0.0,
        'Possibly covered': 0.35,
        'Uncovered': 1.0,
    }
    total_weight = 0.0
    weighted_penalty = 0.0

    for item in function_results:
        hints = item.get('hints', [])
        weight = 1.0 + 0.5 * len(hints)
        penalty = penalty_map.get(item.get('coverageStatus', 'Uncovered'), 1.0)
        total_weight += weight
        weighted_penalty += weight * penalty

    gap_score = min(100, max(0, round(100.0 * weighted_penalty / total_weight))) if total_weight > 0 else 0

    if gap_score < 20 and all(item.get('coverageStatus') != 'Uncovered' for item in function_results):
        verdict = 'Well Covered'
    elif gap_score < 50:
        verdict = 'Partial Coverage'
    else:
        verdict = 'High Gap'

    return gap_score, verdict


def _build_markdown_report(
    *,
    gap_score: int,
    verdict: str,
    total_functions: int,
    covered_count: int,
    possibly_covered_count: int,
    uncovered_count: int,
    repo_test_files_checked: int,
    files_scanned: int,
    files_skipped: int,
    truncated: bool,
    uncovered_functions: list[dict],
    functions: list[dict],
) -> str:
    """Render a concise masked markdown summary of PR test coverage gaps."""
    lines = [
        '## CodeSentinel Coverage Gap Analysis',
        '',
        f'**Verdict:** {verdict} | **Gap Score:** {gap_score}/100',
        (
            f'**Files Scanned:** {files_scanned} | **Files Skipped:** {files_skipped} | '
            f'**Repo Test Files Checked:** {repo_test_files_checked}'
        ),
        (
            f'**Functions Analyzed:** {total_functions} '
            f'({covered_count} covered, {possibly_covered_count} possibly covered, {uncovered_count} uncovered)'
        ),
    ]

    if truncated:
        lines.append('')
        lines.append('> Analysis output was truncated due to time, file, or function limits.')

    if uncovered_functions:
        lines.extend(['', '### Uncovered Functions', ''])
        for item in uncovered_functions:
            lines.append(
                f"- `{item['qualifiedName']}` in `{item['file']}:{item['line']}` "
                f"({item['riskHint']})"
            )

    possibly = [f for f in functions if f['coverageStatus'] == 'Possibly covered']
    if possibly:
        lines.extend(['', '### Possibly Covered Functions', ''])
        for item in possibly:
            lines.append(
                f"- `{item['qualifiedName']}` in `{item['file']}:{item['line']}` "
                f"({item['riskHint']})"
            )

    if not functions:
        lines.extend(['', 'No added or modified Python/JS/TS functions detected in this PR diff.'])
    elif not uncovered_functions and not possibly:
        lines.extend(['', 'All added or modified functions appear covered by tests.'])

    return '\n'.join(lines)


def analyze_pr_coverage_gaps(
    diff_text: str,
    *,
    repo_tree_entries: list[dict] | None = None,
    fetch_file_fn: Callable[[str], str | None] | None = None,
    max_repo_test_files: int = 10,
    time_budget_sec: float = 2.0,
    max_files: int = 50,
    max_functions: int = 100,
) -> dict:
    """
    Analyze a unified PR diff for test coverage gaps across Python and JS/TS functions.

    Extracts added or modified functions/methods, computes risk hints, checks PR test
    files and up to ``max_repo_test_files`` matching repository test files, redacts all
    code snippets, and returns a structured coverage gap report.
    """
    start_time = time.monotonic()
    parsed_files, truncated = _parse_unified_diff(
        diff_text,
        start_time=start_time,
        time_budget_sec=time_budget_sec,
    )

    pr_test_contents: dict[str, str] = {}
    extracted_funcs: list[_ExtractedFunc] = []
    files_scanned = 0
    files_skipped = 0

    for parsed in parsed_files:
        if parsed.is_deleted or parsed.is_binary:
            files_skipped += 1
            continue

        norm_path = _normalize_path(parsed.file_path)
        if is_test_file(norm_path):
            test_lines = [text for hunk in parsed.hunks for _, text, _ in hunk.lines]
            pr_test_contents[norm_path] = '\n'.join(test_lines)
            continue

        if should_skip_source_file(norm_path):
            files_skipped += 1
            continue

        if truncated or files_scanned >= max_files or len(extracted_funcs) >= max_functions:
            truncated = True
            files_skipped += 1
            continue

        if time.monotonic() - start_time >= time_budget_sec:
            truncated = True
            files_skipped += 1
            continue

        files_scanned += 1
        lang = detect_language(norm_path)
        if lang == 'python':
            file_funcs, timed_out = _extract_python_functions(
                norm_path,
                parsed.hunks,
                start_time=start_time,
                time_budget_sec=time_budget_sec,
            )
        elif lang == 'js_ts':
            file_funcs, timed_out = _extract_jsts_functions(
                norm_path,
                parsed.hunks,
                start_time=start_time,
                time_budget_sec=time_budget_sec,
            )
        else:
            file_funcs, timed_out = [], False

        if timed_out:
            truncated = True

        remaining = max_functions - len(extracted_funcs)
        if len(file_funcs) > remaining:
            extracted_funcs.extend(file_funcs[:remaining])
            truncated = True
        else:
            extracted_funcs.extend(file_funcs)

    # Match candidate repository test files up to max_repo_test_files
    repo_test_paths = _collect_repo_test_paths(repo_tree_entries)
    source_files = {f.file for f in extracted_funcs}

    source_to_repo_tests: dict[str, list[tuple[int, str]]] = {}
    candidate_best_score: dict[str, int] = {}

    for src in source_files:
        matches: list[tuple[int, str]] = []
        for tpath in repo_test_paths:
            score = _score_test_match(tpath, src)
            if score > 0:
                matches.append((score, tpath))
                if tpath not in candidate_best_score or score > candidate_best_score[tpath]:
                    candidate_best_score[tpath] = score
        matches.sort(key=lambda item: (-item[0], item[1]))
        source_to_repo_tests[src] = matches

    ordered_candidates = sorted(
        candidate_best_score.keys(),
        key=lambda p: (-candidate_best_score[p], p),
    )

    fetched_repo_tests: dict[str, str] = {}
    if fetch_file_fn is not None and max_repo_test_files > 0:
        for tpath in ordered_candidates[:max_repo_test_files]:
            if time.monotonic() - start_time >= time_budget_sec:
                truncated = True
                break
            try:
                content = fetch_file_fn(tpath)
            except Exception as exc:  # noqa: BLE001
                logger.warning('Failed to fetch repo test file %s: %s', tpath, type(exc).__name__)
                content = None
            if isinstance(content, str):
                if len(content) > _MAX_TEST_FILE_CHARS:
                    content = content[:_MAX_TEST_FILE_CHARS]
                    truncated = True
                fetched_repo_tests[tpath] = content

    all_loaded_tests: dict[str, str] = {}
    all_loaded_tests.update(pr_test_contents)
    all_loaded_tests.update(fetched_repo_tests)

    # Single-pass identifier indexing avoids O(N_funcs * N_files * len(file)) regex backtracking under 0.1 CPU.
    test_tokens_by_file: dict[str, set[str]] = {}
    for tpath, content in all_loaded_tests.items():
        if time.monotonic() - start_time >= time_budget_sec:
            truncated = True
            break
        capped_content = content[:_MAX_TEST_FILE_CHARS] if len(content) > _MAX_TEST_FILE_CHARS else content
        if len(content) > _MAX_TEST_FILE_CHARS:
            truncated = True
        test_tokens_by_file[tpath] = set(_IDENTIFIER_RE.findall(capped_content))

    function_results: list[dict] = []
    for func in extracted_funcs:
        if time.monotonic() - start_time >= time_budget_sec and not test_tokens_by_file:
            truncated = True
        matched_loaded = [
            tpath for tpath, tokens in test_tokens_by_file.items()
            if func.name in tokens
        ]

        matching_pr_module_tests = [
            tpath for tpath in pr_test_contents
            if _score_test_match(tpath, func.file) > 0
        ]
        matching_repo_module_tests = [tpath for _, tpath in source_to_repo_tests.get(func.file, [])]

        if matched_loaded:
            coverage_status = 'Covered'
            matched_test_files = sorted(matched_loaded)
        elif matching_pr_module_tests or matching_repo_module_tests:
            coverage_status = 'Possibly covered'
            matched_test_files = sorted(set(matching_pr_module_tests + matching_repo_module_tests))
        else:
            coverage_status = 'Uncovered'
            matched_test_files = []

        hints, risk_hint = _compute_risk_hints(func)
        snippet = _build_redacted_snippet(func)

        function_results.append({
            'name': func.name,
            'qualifiedName': func.qualified_name,
            'file': func.file,
            'line': func.line,
            'language': func.language,
            'isPublic': func.is_public,
            'coverageStatus': coverage_status,
            'matchedTestFiles': matched_test_files,
            'hints': hints,
            'riskHint': risk_hint,
            'snippet': snippet,
        })

    uncovered_functions = [f for f in function_results if f['coverageStatus'] == 'Uncovered']
    covered_count = sum(1 for f in function_results if f['coverageStatus'] == 'Covered')
    possibly_covered_count = sum(1 for f in function_results if f['coverageStatus'] == 'Possibly covered')
    uncovered_count = len(uncovered_functions)

    gap_score, coverage_verdict = _compute_gap_score_and_verdict(function_results)
    scan_time_ms = round((time.monotonic() - start_time) * 1000.0, 2)

    markdown_report = _build_markdown_report(
        gap_score=gap_score,
        verdict=coverage_verdict,
        total_functions=len(function_results),
        covered_count=covered_count,
        possibly_covered_count=possibly_covered_count,
        uncovered_count=uncovered_count,
        repo_test_files_checked=len(fetched_repo_tests),
        files_scanned=files_scanned,
        files_skipped=files_skipped,
        truncated=truncated,
        uncovered_functions=uncovered_functions,
        functions=function_results,
    )

    return {
        'gapScore': gap_score,
        'coverageVerdict': coverage_verdict,
        'totalFunctions': len(function_results),
        'coveredCount': covered_count,
        'possiblyCoveredCount': possibly_covered_count,
        'uncoveredCount': uncovered_count,
        'repoTestFilesChecked': len(fetched_repo_tests),
        'filesScanned': files_scanned,
        'filesSkipped': files_skipped,
        'truncated': truncated,
        'scanTimeMs': scan_time_ms,
        'functions': function_results,
        'uncoveredFunctions': uncovered_functions,
        'markdownReport': markdown_report,
    }
