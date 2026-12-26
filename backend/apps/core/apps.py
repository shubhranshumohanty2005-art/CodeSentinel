# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

import logging
from django.apps import AppConfig

logger = logging.getLogger(__name__)


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'
    verbose_name = 'Core'

    def ready(self):
        from apps.core.logging_utils import init_sentry
        init_sentry()
        try:
            from apps.core.job_queue import start_queue_worker_once
            start_queue_worker_once()
        except Exception as exc:
            logger.warning('Job queue worker failed to start: %s', type(exc).__name__)
