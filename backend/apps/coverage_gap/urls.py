"""Coverage Gap URL configuration."""
from django.urls import path
from . import views

urlpatterns = [
    path('', views.analyze_coverage_gaps_view, name='coverage_gap_analyze'),
    path('report/<str:repo_id>/<int:pr_number>/', views.get_report_view, name='coverage_gap_get_report'),
]
