# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Agents URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('repo-health/run/', views.run_health_agent_view, name='run_health_agent'),
    path('repo-health/estimate/', views.repo_health_estimate_view, name='repo_health_estimate'),
    path('repo-health/batch/run/', views.batch_run_health_agent_view, name='batch_run_health_agent'),
    path('repo-health/batch/run/<str:run_id>/', views.batch_run_status_view, name='batch_run_status'),
    path('repo-health/batch/run/<str:run_id>/cancel/', views.batch_run_cancel_view, name='batch_run_cancel'),
    path('repo-health/report/<str:repo_id>/', views.get_health_report_view, name='get_health_report'),
]
