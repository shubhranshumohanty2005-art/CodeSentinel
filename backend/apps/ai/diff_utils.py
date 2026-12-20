# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Utilities for filtering and capping repository diffs and file payloads before sending to AI models.

Skips lockfiles, binary/media assets, sourcemaps, and minified bundles, and
truncates oversized files to keep prompts fast and within context limits.
"""
import os

SKIP_FILENAMES = {
    'package-lock.json',
    'yarn.lock',
    'pnpm-lock.yaml',
    'poetry.lock',
    'pipfile.lock',
    'cargo.lock',
    'gemfile.lock',
    'composer.lock',
    'go.sum',
    'bun.lockb',
    'shrinkwrap.json',
    '.ds_store',
}

SKIP_EXTENSIONS = (
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.ico', '.bmp', '.tiff',
    '.woff', '.woff2', '.ttf', '.eot', '.otf',
    '.pdf', '.zip', '.tar', '.gz', '.bz2', '.7z', '.rar',
    '.exe', '.dll', '.so', '.dylib', '.bin', '.dat', '.pyc', '.pyo', '.class', '.jar',
    '.mp4', '.mp3', '.wav', '.ogg', '.webm', '.mov',
    '.min.js', '.min.css', '.bundle.js', '.bundle.css', '.map',
)

DEFAULT_MAX_FILE_CHARS = 10000
DEFAULT_MAX_TOTAL_CHARS = 30000


def should_skip_file(file_path):
    """Return True if a file path is a lockfile, binary asset, sourcemap, or minified file."""
    if not file_path:
        return True
    lower = file_path.strip().lower()
    base = os.path.basename(lower)
    if base in SKIP_FILENAMES:
        return True
    if any(lower.endswith(ext) for ext in SKIP_EXTENSIONS):
        return True
    if '/dist/' in f'/{lower}' or '/build/' in f'/{lower}' or '/vendor/' in f'/{lower}':
        if lower.endswith('.js') or lower.endswith('.css'):
            return True
    return False


def parse_diff_by_file(diff_text):
    """Split a unified diff into per-file `(file_path, diff_chunk)` tuples."""
    if not diff_text:
        return []
    files = []
    current_file = None
    current_lines = []

    for line in diff_text.split('\n'):
        if line.startswith('diff --git'):
            if current_file is not None:
                files.append((current_file, '\n'.join(current_lines)))
            parts = line.split(' b/')
            current_file = parts[-1].strip() if len(parts) > 1 else 'unknown'
            current_lines = [line]
        else:
            current_lines.append(line)

    if current_file is not None:
        files.append((current_file, '\n'.join(current_lines)))

    return files


def truncate_text(text, max_chars):
    """Truncate text cleanly at max_chars with an explicit marker."""
    if not text or len(text) <= max_chars:
        return text or ''
    return f"{text[:max_chars]}\n... [truncated {len(text) - max_chars} chars]"


def filter_and_cap_diff(
    diff_text,
    max_total_chars=DEFAULT_MAX_TOTAL_CHARS,
    max_file_chars=DEFAULT_MAX_FILE_CHARS,
):
    """
    Filter lockfiles/binaries/minified files from a unified diff and cap size.

    Returns:
        tuple: (capped_diff_text, kept_file_diffs, skipped_files)
    """
    raw_files = parse_diff_by_file(diff_text)
    if not raw_files and diff_text:
        # Fallback if diff doesn't have standard `diff --git` headers
        capped = truncate_text(diff_text, max_total_chars)
        return capped, [('diff', capped)], []

    kept_file_diffs = []
    skipped_files = []
    total_chars = 0

    for file_path, content in raw_files:
        if should_skip_file(file_path):
            skipped_files.append(file_path)
            continue

        if 'Binary files ' in content and ' differ' in content and len(content) < 500:
            skipped_files.append(file_path)
            continue

        truncated = truncate_text(content, max_file_chars)
        remaining = max_total_chars - total_chars
        if remaining <= 0:
            skipped_files.append(file_path)
            continue

        if len(truncated) > remaining:
            truncated = truncate_text(truncated, remaining)

        kept_file_diffs.append((file_path, truncated))
        total_chars += len(truncated)

    capped_diff = '\n'.join(chunk for _, chunk in kept_file_diffs)
    return capped_diff, kept_file_diffs, skipped_files
