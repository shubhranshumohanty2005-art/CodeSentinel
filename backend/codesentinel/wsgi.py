# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
WSGI config for CodeSentinel project.
"""
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'codesentinel.settings')
application = get_wsgi_application()
