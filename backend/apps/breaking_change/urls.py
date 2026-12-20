# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Breaking Change Detector URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('', views.analyze_breaking_changes_view, name='breaking_change_analyze'),
    path('report/<str:repo_id>/<int:pr_number>/', views.get_report_view, name='breaking_change_get_report'),
]
