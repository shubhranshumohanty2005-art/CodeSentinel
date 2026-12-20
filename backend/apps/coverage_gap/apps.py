# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""AppConfig for PR Coverage Gap Analyzer."""
from django.apps import AppConfig


class CoverageGapConfig(AppConfig):
    """Configuration for the PR coverage gap analyzer application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.coverage_gap'
