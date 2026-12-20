# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

from django.apps import AppConfig


class BugTriageConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.bug_triage'
    verbose_name = 'Bug Triage'
