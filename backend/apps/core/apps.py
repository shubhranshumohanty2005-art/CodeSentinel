# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'
    verbose_name = 'Core'

    def ready(self):
        from apps.core.logging_utils import init_sentry
        init_sentry()
        # Do NOT spawn the background job queue thread here: Gunicorn uses
        # preload_app = True, and starting a Redis-polling thread before fork()
        # causes inherited-lock deadlocks and shared SSL sockets across workers.
        # Gunicorn starts the consumer safely in gunicorn.conf.py post_fork().
