"""AppConfig for PR Coverage Gap Analyzer."""
from django.apps import AppConfig


class CoverageGapConfig(AppConfig):
    """Configuration for the PR coverage gap analyzer application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.coverage_gap'
