# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""AppConfig for Security Scan."""
from django.apps import AppConfig


class SecurityScanConfig(AppConfig):
    """Configuration for the PR security scan application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.security_scan'
