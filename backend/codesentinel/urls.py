# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
CodeSentinel URL Configuration
"""
from django.urls import path, include
from apps.core.honeypot_views import honeypot_view
from apps.core.urls import queue_urlpatterns
from apps.core.views import health_check, public_status, get_job_status_view, csp_report_view
from apps.github_integration.views import list_repos

urlpatterns = [
    path('api/internal/export', honeypot_view, name='honeypot_internal_export_noslash'),
    path('api/internal/export/', honeypot_view, name='honeypot_internal_export'),
    path('api/admin/dump', honeypot_view, name='honeypot_admin_dump_noslash'),
    path('api/admin/dump/', honeypot_view, name='honeypot_admin_dump'),
    path('api/internal/config/', honeypot_view, name='honeypot_internal_config'),
    path('api/debug/env/', honeypot_view, name='honeypot_debug_env'),
    path('api/health', health_check, name='health_check_noslash'),
    path('api/health/', health_check, name='health_check'),
    path('api/csp-report', csp_report_view, name='csp_report_noslash'),
    path('api/csp-report/', csp_report_view, name='csp_report'),
    path('api/status', public_status, name='public_status_noslash'),
    path('api/status/', public_status, name='public_status'),
    path('api/jobs/<str:repo_id>/<str:job_id>/', get_job_status_view, name='job_status'),
    path('api/queue/', include((queue_urlpatterns, 'core_queue'))),
    path('api/repos', list_repos, name='list_repos_root_noslash'),
    path('api/repos/', list_repos, name='list_repos_root'),
    path('api/auth/', include('apps.core.urls')),
    path('api/pr-review/', include('apps.pr_review.urls')),
    path('api/docs/', include('apps.docs_generator.urls')),
    path('api/bug-triage/', include('apps.bug_triage.urls')),
    path('api/test-scaffolding/', include('apps.test_scaffolding.urls')),
    path('api/security-scan/', include('apps.security_scan.urls')),
    path('api/dep-health/', include('apps.dep_health.urls')),
    path('api/coverage-gaps/', include('apps.coverage_gap.urls')),
    path('api/breaking-changes/', include('apps.breaking_change.urls')),
    path('api/github/', include('apps.github_integration.urls')),
    path('api/agents/', include('apps.agents.urls')),
]
