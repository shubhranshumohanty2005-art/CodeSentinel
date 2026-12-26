# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Test Scaffolding Generator service with parallel GitHub reads, Redis caching,
and SSE progress callbacks.
"""
from concurrent.futures import ThreadPoolExecutor
import logging
import uuid
from apps.ai.ai_client import generate
from apps.ai.diff_utils import truncate_text
from apps.ai.prompts.templates import test_scaffolding_prompt
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import sanitize_cache_segment
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger(__name__)
TESTS_CACHE_TTL = 3600

LANGUAGE_MAP = {
    '.py': 'python',
    '.js': 'javascript',
    '.jsx': 'javascript',
    '.ts': 'typescript',
    '.tsx': 'typescript',
    '.java': 'java',
    '.go': 'go',
    '.rb': 'ruby',
    '.rs': 'rust',
    '.cpp': 'cpp',
    '.c': 'c',
    '.cs': 'csharp',
    '.php': 'php',
    '.swift': 'swift',
    '.kt': 'kotlin',
}

FRAMEWORK_DETECTORS = {
    'python': {
        'files': ['pytest.ini', 'setup.cfg', 'pyproject.toml', 'conftest.py'],
        'requirements_keywords': ['pytest'],
        'default': 'pytest',
    },
    'javascript': {
        'package_keywords': ['jest', 'vitest', 'mocha', 'jasmine'],
        'default': 'jest',
    },
    'typescript': {
        'package_keywords': ['jest', 'vitest', 'mocha'],
        'default': 'jest',
    },
    'java': {'default': 'junit'},
    'go': {'default': 'testing'},
    'ruby': {'default': 'rspec'},
    'rust': {'default': 'cargo test'},
    'cpp': {'default': 'gtest'},
    'csharp': {'default': 'xunit'},
}


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _detect_language(file_path):
    """Detect programming language from file extension."""
    for ext, lang in LANGUAGE_MAP.items():
        if file_path.endswith(ext):
            return lang
    return 'unknown'


def _detect_test_framework(token, owner, repo, language):
    return _detect_test_framework_fast(token, owner, repo, language, set())


def _detect_test_framework_fast(token, owner, repo, language, tree_paths):
    """Detect the test framework used in the repo using pre-fetched tree paths."""
    detector = FRAMEWORK_DETECTORS.get(language, {})

    if language == 'python':
        for check_file in detector.get('files', []):
            if check_file in tree_paths:
                return 'pytest'
        if 'requirements.txt' in tree_paths:
            try:
                req = gh.get_file_content(token, owner, repo, 'requirements.txt')
                content = req.get('decoded_content', '')
                for kw in detector.get('requirements_keywords', []):
                    if kw in content.lower():
                        return kw
            except Exception:
                pass

    if language in ('javascript', 'typescript'):
        if 'package.json' in tree_paths or not tree_paths:
            try:
                pkg = gh.get_file_content(token, owner, repo, 'package.json')
                content = pkg.get('decoded_content', '')
                for kw in detector.get('package_keywords', []):
                    if kw in content.lower():
                        return kw
            except Exception:
                pass

    return detector.get('default', 'unknown')


def generate_tests(
    token, owner, repo, file_path, repo_id,
    function_name=None, job_id=None, progress_cb=None, uid='anonymous',
):
    """Generate unit tests for a file or function with per-user Redis caching by file SHA."""
    _report_progress(
        repo_id, job_id, progress_cb, 'fetching_diff', 10,
        'Fetching source file & repo structure...', uid=uid,
    )

    language = _detect_language(file_path)
    if language == 'unknown':
        raise ValueError(f"Unsupported file type: {file_path}")

    with ThreadPoolExecutor(max_workers=2) as executor:
        file_future = executor.submit(gh.get_file_content, token, owner, repo, file_path)
        tree_future = executor.submit(gh.get_repo_tree, token, owner, repo)

        file_data = file_future.result()
        file_content = truncate_text(file_data.get('decoded_content', ''), 15000)
        file_sha = file_data.get('sha', 'head')

        try:
            tree_data = tree_future.result()
            tree_paths = {item['path'] for item in tree_data.get('tree', [])}
        except Exception:
            tree_paths = set()

    safe_uid = sanitize_cache_segment(uid)
    safe_owner = sanitize_cache_segment(owner)
    safe_repo = sanitize_cache_segment(repo)
    safe_path = sanitize_cache_segment(file_path, allow_slash=True, max_len=256)
    safe_sha = sanitize_cache_segment(file_sha)
    safe_fn = sanitize_cache_segment(function_name, max_len=128) if function_name else ''
    cache_key = f"ai_cache:tests:{safe_uid}:{safe_owner}/{safe_repo}:{safe_path}:{safe_sha}:{safe_fn}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Tests loaded from cache!', uid=uid)
        if job_id:
            db.clear_job_status(repo_id, job_id, uid=uid)
        return cached

    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 35, 'Detecting test framework...', uid=uid)
    test_framework = _detect_test_framework_fast(token, owner, repo, language, tree_paths)

    _report_progress(
        repo_id, job_id, progress_cb, 'calling_ai', 55,
        f'Generating {test_framework} tests with AI...', uid=uid,
    )

    system, user_prompt = test_scaffolding_prompt(
        file_content, file_path, language, test_framework, function_name
    )
    result = generate(user_prompt, system=system)

    test_id = f"test_{uuid.uuid4().hex[:8]}"
    test_data = {
        'filePath': file_path,
        'generatedTest': result['content'],
        'language': language,
        'testFramework': test_framework,
        'functionName': function_name,
        'aiProvider': result['provider'],
    }

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving generated tests...', uid=uid)
    db.save_test(repo_id, test_id, test_data, uid=uid)

    final = {**test_data, 'id': test_id}
    cache_set_json(cache_key, final, TESTS_CACHE_TTL)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Tests generated!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return final


def commit_test_to_github(token, owner, repo, test_path, content, message):
    """Commit generated test file to the repository."""
    try:
        return gh.create_or_update_file(
            token, owner, repo, test_path, content, message
        )
    except Exception as e:
        logger.error(f"Failed to commit test file: {e}")
        raise
