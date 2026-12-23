# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Local-only feature gates.

Every helper here returns True ONLY for an explicit opt-in flag in a local/dev/test
process. It is always False in production: hosting-platform markers (Render, Cloud
Run, Azure) and a non-DEBUG/non-TESTING process force it off. This makes local fakes
(auth bypass, fake GitHub) impossible to enable in a production build or on Render.
"""

from __future__ import annotations

import logging
import os

from django.conf import settings

logger = logging.getLogger(__name__)

# Env vars set only by real hosting platforms.
PRODUCTION_ENV_MARKERS = ('RENDER', 'RENDER_EXTERNAL_URL', 'K_SERVICE', 'WEBSITE_SITE_NAME')


def is_production_environment() -> bool:
    return any(os.getenv(marker) for marker in PRODUCTION_ENV_MARKERS)


def local_dev_enabled(flag_env: str) -> bool:
    """True only when ``flag_env`` is set to a truthy value in a local/dev/test process."""
    raw = (os.getenv(flag_env) or '').strip().lower()
    if raw not in ('1', 'true', 'yes', 'on'):
        return False
    if is_production_environment():
        logger.error('Local-dev flag %s refused: production environment detected.', flag_env)
        return False
    if not (getattr(settings, 'DEBUG', False) or getattr(settings, 'TESTING', False)):
        logger.error('Local-dev flag %s refused: DEBUG/TESTING is off.', flag_env)
        return False
    return True
