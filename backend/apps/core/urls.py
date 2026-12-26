# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Core app URL configuration — auth session endpoint.
"""
from django.urls import path
from . import views
from . import data_views
from . import queue_views

urlpatterns = [
    path('session/', views.create_session, name='create_session'),
    path('integrity-token/', views.get_integrity_token, name='get_integrity_token'),
    path('me/', views.get_current_user, name='get_current_user'),
    path('data/download/', data_views.download_my_data, name='download_my_data'),
    path('data/delete/', data_views.delete_my_account, name='delete_my_account'),
    path('data/disconnect-github/', data_views.disconnect_github, name='disconnect_github'),
    path('data/consent/', data_views.save_consent, name='save_consent'),
]

queue_urlpatterns = [
    path('jobs/', queue_views.enqueue_job_view, name='queue_enqueue_job'),
    path('jobs/<str:job_id>/', queue_views.get_queued_job_view, name='queue_job_status'),
]
