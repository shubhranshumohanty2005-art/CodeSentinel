"""AppConfig for Dependency Health."""
from django.apps import AppConfig


class DepHealthConfig(AppConfig):
    """Configuration for the repository dependency health application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.dep_health'
