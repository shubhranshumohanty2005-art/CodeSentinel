# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""AppConfig for Breaking Change Detector."""
from django.apps import AppConfig


class BreakingChangeConfig(AppConfig):
    """Configuration for the PR breaking-change detection application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.breaking_change'
