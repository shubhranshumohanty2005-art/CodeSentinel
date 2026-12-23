import sys
sys.path.insert(0, r'D:\PROJECT\DevLog AI2\backend')

from apps.core.validation import require_ai_consent, AI_CONSENT_VERSION, VALID_CONSENT_VERSIONS

# Test 1: Normal route with valid old version (should pass)
try:
    result = require_ai_consent({'ai_consent': True, 'ai_consent_version': '2026-12-04'}, require_current_version=False)
    print(f'Test 1 PASS: Normal route accepts old version 2026-12-04, got version={result["version"]}')
except Exception as e:
    print(f'Test 1 FAIL: {e}')

# Test 2: Normal route with current version (should pass)
try:
    result = require_ai_consent({'ai_consent': True, 'ai_consent_version': '2026-12-24'}, require_current_version=False)
    print(f'Test 2 PASS: Normal route accepts current version 2026-12-24')
except Exception as e:
    print(f'Test 2 FAIL: {e}')

# Test 3: Batch run with require_current_version=True and old version (should fail)
try:
    result = require_ai_consent({'ai_consent': True, 'ai_consent_version': '2026-12-04'}, require_current_version=True)
    print(f'Test 3 FAIL: Batch run should reject old version, but got version={result["version"]}')
except Exception as e:
    print(f'Test 3 PASS: Batch run rejects old version')

# Test 4: Batch run with require_current_version=True and current version (should pass)
try:
    result = require_ai_consent({'ai_consent': True, 'ai_consent_version': '2026-12-24'}, require_current_version=True)
    print(f'Test 4 PASS: Batch run accepts current version 2026-12-24')
except Exception as e:
    print(f'Test 4 FAIL: {e}')

# Test 5: Invalid version (should fail)
try:
    result = require_ai_consent({'ai_consent': True, 'ai_consent_version': '2025-01-01'}, require_current_version=False)
    print(f'Test 5 FAIL: Invalid version should be rejected')
except Exception as e:
    print(f'Test 5 PASS: Invalid version rejected')

# Test 6: No version provided (should default to current)
try:
    result = require_ai_consent({'ai_consent': True}, require_current_version=False)
    print(f'Test 6 PASS: No version defaults to {AI_CONSENT_VERSION}')
except Exception as e:
    print(f'Test 6 FAIL: {e}')

# Test 7: No ai_consent (should raise ConsentRequiredError)
from apps.core.validation import ConsentRequiredError
try:
    result = require_ai_consent({'ai_consent': False}, require_current_version=False)
    print('Test 7 FAIL: Should have raised ConsentRequiredError')
except ConsentRequiredError:
    print('Test 7 PASS: ConsentRequiredError raised when ai_consent is False')
except Exception as e:
    print(f'Test 7 FAIL: Wrong exception: {e}')

# Test 8: Missing ai_consent key (should raise ConsentRequiredError)
try:
    result = require_ai_consent({}, require_current_version=False)
    print('Test 8 FAIL: Should have raised ConsentRequiredError')
except ConsentRequiredError:
    print('Test 8 PASS: ConsentRequiredError raised when ai_consent is missing')

# Test 9: Batch run with no version and require_current_version=True (should fail - defaults to current but...)
try:
    result = require_ai_consent({'ai_consent': True}, require_current_version=True)
    # This should pass since default version is current
    print(f'Test 9 PASS: Batch run with no version and require_current_version=True, got version={result["version"]}')
except Exception as e:
    print(f'Test 9 FAIL: {e}')

print('\n--- All tests completed ---')
