# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Data management views — download, delete, disconnect, consent recording.

Business logic is intentionally thin: parse request → call firestore_client → return response.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
from apps.core.throttling import AuthDataIPThrottle, AuthDataUserThrottle, IPBurstRateThrottle
from apps.core.validation import (
    InputValidationError,
    parse_bool,
    parse_string,
    reject_unknown_fields,
    validate_iso_timestamp,
)

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}


def _validate_empty_body(request):
    """Reject unexpected body payloads while allowing empty POST/DELETE bodies."""
    raw_req = getattr(request, '_request', request)
    if not raw_req.body:
        return
    content_type = (request.content_type or '').split(';', 1)[0].strip().lower()
    if content_type == 'multipart/form-data' and not raw_req.POST and not raw_req.FILES:
        return
    reject_unknown_fields(request.data, set(), allow_empty=True)


@api_view(['GET'])
@throttle_classes([AuthDataUserThrottle, AuthDataIPThrottle, IPBurstRateThrottle])
def download_my_data(request):
    """
    GET /api/auth/data/download/

    Returns all stored data for the authenticated user as JSON.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'AUTH', key_prefix='data_download', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        with ThreadPoolExecutor(max_workers=12) as executor:
            f_user = executor.submit(db.get_user, uid)
            f_repos = executor.submit(db.get_user_repos, uid)
            f_consents = executor.submit(db.get_consent_records, uid)
            f_pr_reviews = executor.submit(db.get_user_pr_reviews, uid)
            f_docs = executor.submit(db.get_user_docs, uid)
            f_triage = executor.submit(db.get_user_triage_reports, uid)
            f_tests = executor.submit(db.get_user_test_scaffolds, uid)
            f_health = executor.submit(db.get_user_health_reports, uid)
            f_scans = executor.submit(db.get_user_security_scans, uid)
            f_dep_health = executor.submit(db.get_user_dep_health_reports, uid)
            f_coverage_gaps = executor.submit(db.get_user_coverage_gap_reports, uid)
            f_breaking_changes = executor.submit(db.get_user_breaking_change_reports, uid)
            user_profile = dict(f_user.result() or {})
            repos = f_repos.result()
            consent_records = f_consents.result()
            pr_reviews = f_pr_reviews.result()
            docs = f_docs.result()
            triage_reports = f_triage.result()
            test_scaffolds = f_tests.result()
            health_reports = f_health.result()
            security_scans = f_scans.result()
            dep_health_reports = f_dep_health.result()
            coverage_gap_reports = f_coverage_gaps.result()
            breaking_change_reports = f_breaking_changes.result()
        # Remove encrypted token from export
        user_profile.pop('githubTokenEncrypted', None)

        response = Response({
            'exportedAt': datetime.now(timezone.utc).isoformat(),
            'uid': uid,
            'profile': user_profile,
            'connectedRepos': repos,
            'consentRecords': consent_records,
            'prReviews': pr_reviews,
            'docs': docs,
            'triageReports': triage_reports,
            'testScaffolds': test_scaffolds,
            'healthReports': health_reports,
            'securityScans': security_scans,
            'depHealthReports': dep_health_reports,
            'coverageGapReports': coverage_gap_reports,
            'breakingChangeReports': breaking_change_reports,
        })
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in download_my_data')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['DELETE'])
@throttle_classes([AuthDataUserThrottle, AuthDataIPThrottle, IPBurstRateThrottle])
def delete_my_account(request):
    """
    DELETE /api/auth/data/delete/

    Deletes all user data from Firestore (profile, repos, analysis results)
    and marks the account for Firebase Auth deletion.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'AUTH', key_prefix='data_delete', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            _validate_empty_body(request)
        except InputValidationError:
            response = Response({'error': 'Request body must be empty.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            db.delete_user_data(uid)
            db.invalidate_github_token_cache(uid)
            from apps.github_integration.services import invalidate_user_repos_cache
            invalidate_user_repos_cache(uid)
            db.clear_user_redis_data(uid)

            # Attempt to delete Firebase Auth user
            try:
                from apps.core.firebase_auth import _get_firebase_app
                app = _get_firebase_app()
                if app:
                    from firebase_admin import auth
                    auth.delete_user(uid)
            except Exception as e:
                logger.warning(f"Could not delete Firebase Auth user {uid}: {e}")

            response = Response({'message': 'Account and data deleted successfully.'})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            logger.error(f"Failed to delete user data for {uid}: {e}")
            response = Response({'error': 'Deletion failed. Please try again or contact support.'}, status=500)
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in delete_my_account')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
@throttle_classes([AuthDataUserThrottle, AuthDataIPThrottle, IPBurstRateThrottle])
def disconnect_github(request):
    """
    POST /api/auth/data/disconnect-github/

    Removes the stored (encrypted) GitHub token from Firestore.
    The user must re-authenticate to reconnect.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'AUTH', key_prefix='data_disconnect_gh', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            _validate_empty_body(request)
        except InputValidationError:
            response = Response({'error': 'Request body must be empty.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        db.create_or_update_user(uid, {'githubTokenEncrypted': '', 'githubLogin': ''})
        db.invalidate_github_token_cache(uid)
        from apps.github_integration.services import invalidate_user_repos_cache
        invalidate_user_repos_cache(uid)
        response = Response({'message': 'GitHub disconnected. Token removed.'})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in disconnect_github')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
@throttle_classes([AuthDataUserThrottle, AuthDataIPThrottle, IPBurstRateThrottle])
def save_consent(request):
    """
    POST /api/auth/data/consent/

    Stores a consent record (timestamp, policy version, choices) in Firestore
    for the authenticated user.

    Body: { "essential": true, "functional": true, "analytics": false, "version": "1.0.0", "timestamp": "..." }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'AUTH', key_prefix='data_consent', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(
                request.data,
                {'essential', 'functional', 'analytics', 'version', 'timestamp'},
                allow_empty=True,
            )
            essential = parse_bool(data.get('essential'), 'essential', default=True)
            functional = parse_bool(data.get('functional'), 'functional', default=False)
            analytics = parse_bool(data.get('analytics'), 'analytics', default=False)
            version = parse_string(
                data.get('version'),
                'version',
                min_len=0,
                max_len=32,
                strip=True,
                allow_none=True,
                default='',
            )
            timestamp = validate_iso_timestamp(
                data.get('timestamp'),
                'timestamp',
                default=datetime.now(timezone.utc).isoformat(),
            )
        except InputValidationError:
            response = Response({'error': 'Invalid consent payload.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        consent_data = {
            'essential': essential,
            'functional': functional,
            'analytics': analytics,
            'policyVersion': version,
            'timestamp': timestamp,
        }

        db.save_consent_record(uid, consent_data)
        response = Response({'message': 'Consent recorded.'})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in save_consent')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
