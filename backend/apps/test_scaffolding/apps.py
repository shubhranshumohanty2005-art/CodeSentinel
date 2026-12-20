# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

from django.apps import AppConfig


class TestScaffoldingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.test_scaffolding'
    verbose_name = 'Test Scaffolding'
