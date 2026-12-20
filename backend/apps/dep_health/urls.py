# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Dependency Health URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('', views.analyze_dep_health_view, name='dep_health_analyze'),
    path('report/<str:repo_id>/', views.get_report_view, name='dep_health_get_report'),
]
