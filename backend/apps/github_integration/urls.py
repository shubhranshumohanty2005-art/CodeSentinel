# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""GitHub integration URL configuration."""
from django.urls import path
from . import views, webhook_views

urlpatterns = [
    path('repos/', views.list_repos, name='list_repos'),
    path('repos/connect/', views.connect_repo, name='connect_repo'),
    path('repos/disconnect/', views.disconnect_repo, name='disconnect_repo'),
    path('webhook/', webhook_views.github_webhook_view, name='github_webhook'),
    path('webhook', webhook_views.github_webhook_view, name='github_webhook_noslash'),
]
