# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Security Scan URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('', views.scan_pr_view, name='security_scan_pr'),
    path('post-to-github/', views.post_to_github_view, name='security_scan_post_to_github'),
    path('report/<str:repo_id>/<int:pr_number>/', views.get_report_view, name='security_scan_get_report'),
]
