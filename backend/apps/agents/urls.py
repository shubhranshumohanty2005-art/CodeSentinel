# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Agents URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('repo-health/run/', views.run_health_agent_view, name='run_health_agent'),
    path('repo-health/report/<str:repo_id>/', views.get_health_report_view, name='get_health_report'),
    path('repo-health/batch/run/', views.run_batch_health_view, name='run_batch_health_agent'),
    path('repo-health/batch/run/<str:run_id>/', views.get_batch_run_status_view, name='get_batch_run_status'),
]
