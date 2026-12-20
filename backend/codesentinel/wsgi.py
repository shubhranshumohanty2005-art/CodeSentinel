# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
WSGI config for CodeSentinel project.
"""
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'codesentinel.settings')

try:
    from codesentinel.sentry_setup import init_sentry
    init_sentry()
except Exception:
    pass

application = get_wsgi_application()
